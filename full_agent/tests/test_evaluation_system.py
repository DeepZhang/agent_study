from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from full_agent.core.models import ExecutionContext, SourceRef
from full_agent.evaluation_system.models import (
    EvaluationCase,
    EvaluationExpectation,
    EvaluationMetrics,
    EvaluationResult,
    EvaluationSuite,
    SuiteResult,
)
from full_agent.evaluation_system.runner import EvaluationRunner
from full_agent.planning_system.manager import PlanningManager
from full_agent.planning_system.models import StepAction, StepResult, StepStatus, TaskSpec
from full_agent.runtime.agent import Agent, AgentServices
from full_agent.runtime.control import RunControl
from full_agent.runtime.models import AgentState, RunLimits, RunStatus
from full_agent.runtime.sqlite_store import SQLiteCheckpointStore
from full_agent.tests.test_planning_system import FixedGenerator
from full_agent.tests.test_runtime import FunctionExecutor, plan_data, registry_for, state_for


def case(name, expectation):
    return EvaluationCase(name, "produce ok", ("task_ok",), expectation)


class EvaluationRunnerTest(unittest.TestCase):
    def test_offline_suite_covers_success_fix_replan_budget_and_recovery(self):
        def run_success(_):
            services = AgentServices(
                PlanningManager(FixedGenerator(plan_data())), FunctionExecutor(), registry_for()
            )
            state = state_for()
            Agent(services).run(state)
            return state

        def run_fix(_):
            executor = FunctionExecutor(lambda step, **kwargs: StepResult(
                "bad" if kwargs["phase"] == "build" else "ok"
            ))
            services = AgentServices(
                PlanningManager(FixedGenerator(plan_data())), executor, registry_for()
            )
            state = state_for()
            Agent(services).run(state)
            return state

        def run_replan(_):
            seen = {"b": 0}
            def work(step, **_):
                if step.step_id == "b" and seen["b"] == 0:
                    seen["b"] += 1
                    return StepResult("", StepAction.REPLAN, "new facts")
                return StepResult("ok")
            revised = plan_data(True)
            revised["steps"][1]["objective"] = "updated work"
            services = AgentServices(
                PlanningManager(FixedGenerator(plan_data(True), revised)),
                FunctionExecutor(work), registry_for(),
            )
            state = state_for()
            Agent(services).run(state)
            return state

        def run_budget(_):
            services = AgentServices(
                PlanningManager(FixedGenerator(plan_data())),
                FunctionExecutor(lambda *_, **__: StepResult("same failure")),
                registry_for(),
            )
            state = state_for()
            Agent(services, RunLimits(max_same_failure=2)).run(state)
            return state

        def run_recovery(_):
            with TemporaryDirectory() as directory:
                store = SQLiteCheckpointStore(Path(directory) / "runtime.db")
                state = state_for()
                state.context = ExecutionContext("user", str(uuid4()), str(uuid4()))
                control = RunControl(state, RunLimits())
                plan = PlanningManager(FixedGenerator(plan_data(True))).create_plan(
                    state.task, [], registry_for().list_definitions(), control=control
                )
                plan.steps[0].status = StepStatus.COMPLETED
                plan.steps[0].results = [SourceRef("a-result", "step_output")]
                state.plan, state.plan_history = plan, [deepcopy(plan)]
                state.results["a"] = StepResult("ok", artifact_id="a-result")
                state.status = RunStatus.RUNNING
                store.save(state)
                services = AgentServices(
                    PlanningManager(FixedGenerator(plan_data(True))), FunctionExecutor(),
                    registry_for(), checkpoints=store,
                )
                try:
                    return Agent(services).resume(state.context.run_id)
                finally:
                    store.close()

        runners = {
            "success": run_success,
            "fix": run_fix,
            "replan": run_replan,
            "budget": run_budget,
            "recovery": run_recovery,
        }
        cases = (
            case("success", EvaluationExpectation(RunStatus.COMPLETED, final_answer="ok")),
            case("fix", EvaluationExpectation(
                RunStatus.COMPLETED, final_answer="ok", min_fixes=1
            )),
            case("replan", EvaluationExpectation(
                RunStatus.COMPLETED, min_replans=1, min_fixes=0
            )),
            case("budget", EvaluationExpectation(
                RunStatus.EXHAUSTED, stop_reason="repeated_failure"
            )),
            case("recovery", EvaluationExpectation(
                RunStatus.COMPLETED, final_answer="ok", required_transitions=("running",)
            )),
        )
        current = {"case": None}
        def dispatch(value):
            current["case"] = value.case_id
            return runners[value.case_id](value)
        result = EvaluationRunner(dispatch).run_suite(EvaluationSuite("offline", cases))
        self.assertEqual(result.pass_rate, 1.0)
        self.assertTrue(all(item.passed for item in result.results))

    def test_failure_contains_specific_assertions_and_runner_exception_fails_closed(self):
        state = state_for()
        state.status, state.stop_reason, state.final_answer = RunStatus.FAILED, "bad", None
        result = EvaluationRunner(lambda _: state).evaluate(
            case("expected-success", EvaluationExpectation(RunStatus.COMPLETED, final_answer="ok"))
        )
        self.assertFalse(result.passed)
        self.assertIn("status:failed!=completed", result.failures)
        self.assertIn("final_answer_mismatch", result.failures)

        def explode(_):
            raise RuntimeError("offline runner failure")
        failed = EvaluationRunner(explode).evaluate(
            case("exception", EvaluationExpectation(RunStatus.COMPLETED))
        )
        self.assertEqual(failed.error_type, "RuntimeError")
        self.assertEqual(failed.failures, ("runner_exception:RuntimeError",))

    def test_baseline_comparison_detects_pass_and_resource_regressions(self):
        old = EvaluationResult(
            "a", True, "completed", "ok", "ok",
            EvaluationMetrics(total_tokens=100, duration_ms=10),
        )
        baseline = SuiteResult("suite", (old,), 1.0)
        newer = EvaluationResult(
            "a", False, "failed", "bad", None,
            EvaluationMetrics(total_tokens=151, duration_ms=16), ("status",),
        )
        report = EvaluationRunner.compare(
            baseline, SuiteResult("suite", (newer,), 0.0)
        )
        self.assertFalse(report.passed)
        self.assertEqual(
            {item.kind for item in report.regressions},
            {"pass_to_fail", "token_regression", "latency_regression"},
        )


if __name__ == "__main__":
    unittest.main()

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from full_agent.config import MemoryConfig
from full_agent.core.models import ExecutionContext, SourceRef
from full_agent.memory_system.factory import create_memory_service
from full_agent.memory_system.models import MemoryRecord, RecallResult
from full_agent.memory_system.policy import (
    AutomaticMemory,
    MemoryCandidate,
    MemoryPolicy,
    PostStepMemoryReport,
)
from full_agent.planning_system.models import (
    CheckResult,
    PlanStep,
    StepResult,
    TaskSpec,
    VerificationReport,
    VerificationStatus,
)
from full_agent.runtime.agent import Agent, AgentServices
from full_agent.runtime.models import AgentState, RunStatus
from full_agent.tests.test_runtime import FunctionExecutor, plan_data, registry_for, state_for
from full_agent.planning_system.manager import PlanningManager
from full_agent.tests.test_planning_system import FixedGenerator


class FakeMemory:
    def __init__(self, records):
        self.records = records
        self.queries = []

    def recall_details(self, user_id, query, limit=5, **kwargs):
        self.queries.append((user_id, query, limit, kwargs))
        return RecallResult(self.records[:limit], "keyword")

    def remember(self, record, *, expected_version_id=None):
        raise AssertionError("not used")


def report(passed=True, detail="结果缺少来源"):
    status = VerificationStatus.PASSED if passed else VerificationStatus.FAILED
    return VerificationReport(
        "step", 1, [CheckResult("check", status, detail)], "a", {"a": "artifact"}
    )


class AutomaticMemoryTest(unittest.TestCase):
    def test_recall_uses_fix_feedback_user_scope_and_content_deduplication(self):
        good = MemoryRecord(
            "alice", "每天学习一小时", "preference", SourceRef("m1", "user"),
            memory_id="m1", version_id="v1",
        )
        duplicate = replace(good, memory_id="m2", version_id="v2")
        other_user = replace(good, user_id="bob", memory_id="m3")
        inactive = replace(good, memory_id="m4", active=False)
        memory = FakeMemory([good, duplicate, other_user, inactive])
        automatic = AutomaticMemory(memory, policy=MemoryPolicy(recall_limit=5))
        context = ExecutionContext("alice", "s", "r")
        task = TaskSpec("制定学习计划", ("done",), ("每天只有一小时",))
        step = PlanStep("a", "安排第二天任务", ["ok"])
        items = automatic.recall_for_execution(context, task, step, feedback=report(False))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].item_id, "memory:m1:v1")
        self.assertEqual(items[0].trust_level, "external_data")
        self.assertIn("结果缺少来源", memory.queries[0][1])
        self.assertIn("每天只有一小时", memory.queries[0][1])

    def test_only_verified_step_runs_extractor(self):
        calls = []
        def extract(*args):
            calls.append(args)
            return [MemoryCandidate("用户明确表示每天学习一小时", "preference", "study_time", 60)]
        with TemporaryDirectory() as directory:
            with create_memory_service(MemoryConfig(
                database_path=Path(directory) / "memory.db", semantic_enabled=False
            )) as memory:
                automatic = AutomaticMemory(memory, candidate_extractor=extract)
                context = ExecutionContext("alice", "s", "r")
                task = TaskSpec("学习规划", ("done",))
                step = PlanStep("a", "整理约束", ["ok"])
                result = StepResult("ok", artifact_id="artifact-a")
                skipped = automatic.after_verified_step(context, task, step, result, report(False))
                self.assertFalse(skipped.remembered)
                self.assertEqual(calls, [])
                written = automatic.after_verified_step(context, task, step, result, report(True))
                self.assertEqual(len(written.remembered), 1)
                stored = memory.get("alice", written.remembered[0].memory_id)
                self.assertEqual(stored.value, 60)
                self.assertEqual(stored.source.source_id, "artifact-a")

    def test_version_conflict_keeps_existing_fact_and_is_reported(self):
        def extract(*_):
            return [MemoryCandidate(
                "每天学习两小时", "preference", "study_time", 120,
                expected_version_id="stale-version",
            )]
        with TemporaryDirectory() as directory:
            with create_memory_service(MemoryConfig(
                database_path=Path(directory) / "memory.db", semantic_enabled=False
            )) as memory:
                existing = memory.remember(MemoryRecord(
                    "alice", "每天学习一小时", "preference", SourceRef("message", "caller_confirmed"),
                    fact_key="study_time", value=60,
                ))
                automatic = AutomaticMemory(memory, candidate_extractor=extract)
                context = ExecutionContext("alice", "s", "r")
                task, step = TaskSpec("学习规划", ("done",)), PlanStep("a", "更新", ["ok"])
                result = automatic.after_verified_step(
                    context, task, step, StepResult("ok", artifact_id="verified"), report(True)
                )
                self.assertFalse(result.remembered)
                self.assertEqual(len(result.conflicts), 1)
                self.assertEqual(memory.get("alice", existing.memory_id).value, 60)

    def test_runtime_calls_post_step_hook_and_records_audit_summary(self):
        class Policy:
            calls = []
            def after_verified_step(self, context, task, step, result, verification):
                self.calls.append((context.user_id, step.step_id, result.content))
                return PostStepMemoryReport(skipped=("no_explicit_candidate",))
        policy = Policy()
        services = AgentServices(
            PlanningManager(FixedGenerator(plan_data())), FunctionExecutor(),
            registry_for(), memory_policy=policy,
        )
        state = state_for()
        Agent(services).run(state)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(policy.calls, [("user", "a", "ok")])
        audit = next(item for item in state.history if item.get("type") == "memory_post_step")
        self.assertEqual(audit["skipped"], ["no_explicit_candidate"])


if __name__ == "__main__":
    unittest.main()

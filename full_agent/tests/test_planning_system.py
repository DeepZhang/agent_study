from copy import deepcopy
from dataclasses import FrozenInstanceError
import unittest

from full_agent.core.models import ExecutionContext
from full_agent.llm.client import ModelResponse
from full_agent.planning_system.errors import InvalidModelOutput, InvalidPlan
from full_agent.planning_system.manager import PlanningManager
from full_agent.planning_system.models import (CheckDefinition, CheckResult, StepResult, StepStatus,
    TaskSpec, VerificationStatus)
from full_agent.planning_system.planner import ModelPlanGenerator, json_response
from full_agent.planning_system.validation import parse_plan
from full_agent.planning_system.verification import VerificationContext, VerificationRegistry
from full_agent.runtime.control import RunControl
from full_agent.runtime.models import AgentState, RunLimits


def blueprint():
    return {"steps": [
        {"step_id": "a", "objective": "collect", "expected_output": "facts", "completion_criteria": ["facts"],
         "depends_on": [], "required_tools": ["read"]},
        {"step_id": "b", "objective": "write", "expected_output": "answer", "completion_criteria": ["answer"],
         "depends_on": ["a"], "required_tools": []},
    ]}


class FixedGenerator:
    """测试注入计划提议，不承担模型语义能力。"""
    def __init__(self, *plans):
        self.plans, self.calls = list(plans), []

    def generate(self, task, capabilities, checks, **kwargs):
        kwargs["control"].check()
        self.calls.append({"task": task, "previous": deepcopy(kwargs["previous"]), "feedback": kwargs["feedback"]})
        return deepcopy(self.plans.pop(0))


class PlanningTest(unittest.TestCase):
    def setUp(self):
        self.task = TaskSpec("answer user", ("whole_task",), ("cite sources",))
        self.checks = [CheckDefinition("facts", "facts exist"), CheckDefinition("answer", "answer exists"),
                       CheckDefinition("whole_task", "original requirements", "task")]
        self.control = RunControl(AgentState(ExecutionContext("u", "s", "r"), self.task), RunLimits())

    def parse(self, data):
        return parse_plan(data, self.task, ["read"], self.checks)

    def test_invalid_dependencies_capabilities_and_untrusted_status_are_rejected(self):
        cases = []
        for mutation in (
            lambda d: d["steps"][1].update(step_id="a"),
            lambda d: d["steps"][0].update(depends_on=["b"]),
            lambda d: d["steps"][0].update(depends_on=["missing"]),
            lambda d: d["steps"][0].update(required_tools=["shell"]),
            lambda d: d["steps"][0].update(completion_criteria=["invented"]),
            lambda d: d["steps"][0].update(completion_criteria=["whole_task"]),
            lambda d: d["steps"][0].update(status="completed"),
            lambda d: d.update(constraints=[]),
            lambda d: d.update(steps=[]),
        ):
            data = blueprint()
            mutation(data)
            cases.append(data)
        for data in cases:
            with self.subTest(data=data), self.assertRaises(InvalidPlan):
                self.parse(data)

    def test_task_contract_is_frozen_and_requires_real_global_checks(self):
        with self.assertRaises(FrozenInstanceError):
            self.task.goal = "changed"
        for args in (("goal", ()), ("goal", "whole_task"), ("goal", ("whole_task", "whole_task"))):
            with self.assertRaises(ValueError):
                TaskSpec(*args)
        with self.assertRaises(InvalidPlan):
            parse_plan(blueprint(), TaskSpec("goal", ("unknown",)), ["read"], self.checks)

    def test_scheduler_only_unlocks_dependents_after_verification(self):
        plan = self.parse(blueprint())
        manager = PlanningManager(FixedGenerator())
        self.assertEqual(manager.next_step(plan).step_id, "a")
        plan.steps[0].status = StepStatus.AWAITING_VERIFICATION
        self.assertIsNone(manager.next_step(plan))
        plan.steps[0].status = StepStatus.COMPLETED
        self.assertEqual(manager.next_step(plan).step_id, "b")

    def test_replanning_retains_valid_steps_and_original_contract(self):
        old = self.parse(blueprint())
        old.steps[0].status = StepStatus.COMPLETED
        changed = blueprint()
        changed["steps"][1]["objective"] = "write with newly found evidence"
        generator = FixedGenerator(changed)
        new = PlanningManager(generator).revise_plan(self.task, old, {"reason": "new evidence"}, ["read"],
                                                   self.checks, control=self.control)
        self.assertEqual(new.revision, 2)
        self.assertEqual(new.constraints, ["cite sources"])
        self.assertEqual(new.change_reason, "new evidence")
        self.assertEqual(new.steps[0].status, StepStatus.COMPLETED)
        self.assertEqual(new.steps[1].status, StepStatus.PENDING)
        self.assertEqual(old.revision, 1)

    def test_changed_or_explicitly_invalidated_inputs_invalidate_descendants(self):
        for change, invalidated in ((True, ()), (False, ("a",))):
            old = self.parse(blueprint())
            for step in old.steps:
                step.status = StepStatus.COMPLETED
            data = blueprint()
            if change:
                data["steps"][0]["expected_output"] = "different facts"
            new = PlanningManager(FixedGenerator(data)).revise_plan(self.task, old, {"reason": "input changed"},
                    ["read"], self.checks, invalidated_step_ids=invalidated, control=self.control)
            self.assertTrue(all(s.status == StepStatus.PENDING for s in new.steps))
        with self.assertRaises(InvalidPlan):
            PlanningManager(FixedGenerator(blueprint())).revise_plan(self.task, old, {"reason": "change"},
                ["read"], self.checks, invalidated_step_ids=["missing"], control=self.control)

    def test_model_planner_uses_registered_checks_and_preserves_native_output(self):
        import json
        class Model:
            def respond(inner, request):
                inner.request = request
                return ModelResponse("completed", [{"type": "reasoning", "id": "reasoning-item"}], json.dumps(blueprint()))
        model = Model()
        manager = PlanningManager(ModelPlanGenerator(model))
        plan = manager.create_plan(self.task, ["read"], self.checks, control=self.control)
        self.assertEqual(plan.goal, self.task.goal)
        data = json.loads(model.request["input"][0]["content"])
        self.assertEqual(data["task"]["acceptance_checks"], ["whole_task"])
        self.assertEqual(self.control.state.model_call_count, 1)
        self.assertIn({"type": "reasoning", "id": "reasoning-item"}, self.control.state.history)

    def test_malformed_incomplete_ambiguous_or_nonfinite_json_is_rejected(self):
        for status, text in (("incomplete", '{}'), ("completed", '```json\n{}\n```'),
                             ("completed", '{"steps":[],"steps":[]}'), ("completed", '{"x":NaN}'),
                             ("completed", '{"x":1e999}'), ("completed", '[]')):
            with self.subTest(text=text), self.assertRaises(InvalidModelOutput):
                json_response(ModelResponse(status, text=text))


class VerificationTest(unittest.TestCase):
    def setUp(self):
        self.task = TaskSpec("answer", ("whole_task",))
        self.plan = parse_plan(blueprint(), self.task, ["read"], [CheckDefinition("facts", "facts"),
            CheckDefinition("answer", "answer"), CheckDefinition("whole_task", "whole task", "task")])

    def test_exception_missing_check_or_fake_boolean_is_unverifiable(self):
        for handler in (lambda ctx: True, lambda ctx: (_ for _ in ()).throw(RuntimeError("private")),
                        lambda ctx: CheckResult("facts", "passed", "fake status")):
            registry = VerificationRegistry()
            registry.register(CheckDefinition("facts", "facts"), handler)
            report = registry.verify_step(self.task, self.plan, self.plan.steps[0], StepResult("candidate"), {})
            self.assertFalse(report.passed)
            self.assertTrue(report.unverifiable)
            self.assertNotIn("private", report.checks[0].detail)
        missing = VerificationRegistry().verify_task(self.task, self.plan, {})
        self.assertTrue(missing.unverifiable)

    def test_checks_cannot_mutate_other_checks_or_program_state(self):
        registry = VerificationRegistry()
        def first(ctx):
            ctx.candidate.content = "changed"
            return CheckResult("facts", VerificationStatus.PASSED, "first")
        def second(ctx):
            return CheckResult("answer", VerificationStatus.PASSED if ctx.candidate.content == "original"
                               else VerificationStatus.FAILED, "independent copy")
        registry.register(CheckDefinition("facts", "facts"), first)
        registry.register(CheckDefinition("answer", "answer"), second)
        candidate = StepResult("original")
        context = VerificationContext(self.task, self.plan, {}, self.plan.steps[0], candidate)
        report = registry.evaluate(context, ["facts", "answer"], scope="step")
        self.assertTrue(report.passed)
        self.assertEqual(candidate.content, "original")
        self.assertEqual(report.result_ids, {"a": candidate.artifact_id})

    def test_empty_checks_and_wrong_scope_never_pass(self):
        registry = VerificationRegistry()
        registry.register(CheckDefinition("whole_task", "task only", "task"),
                          lambda ctx: CheckResult("whole_task", VerificationStatus.PASSED, "ok"))
        context = VerificationContext(self.task, self.plan, {}, self.plan.steps[0], StepResult("candidate"))
        self.assertFalse(registry.evaluate(context, [], scope="step").passed)
        self.assertTrue(registry.evaluate(context, ["whole_task"], scope="step").unverifiable)
        with self.assertRaises(ValueError):
            registry.register(CheckDefinition("whole_task", "duplicate"), lambda ctx: None)


if __name__ == "__main__":
    unittest.main()

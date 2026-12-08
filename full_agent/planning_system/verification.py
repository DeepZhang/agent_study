"""可信代码注册验收规则；校验产物与工具证据，不接受模型自行声明通过。"""

from copy import deepcopy
from dataclasses import dataclass
from typing import Callable

from .models import (CheckDefinition, CheckResult, Plan, PlanStep, StepResult, TaskSpec,
                     VerificationReport, VerificationStatus)


@dataclass
class VerificationContext:
    task: TaskSpec
    plan: Plan
    results: dict[str, StepResult]  # 仅包含当前仍有效、已经通过验收的步骤
    step: PlanStep | None = None
    candidate: StepResult | None = None


class VerificationRegistry:
    def __init__(self):
        self._checks: dict[str, tuple[CheckDefinition, Callable]] = {}

    def register(self, definition: CheckDefinition, handler: Callable[[VerificationContext], CheckResult]) -> None:
        if (not isinstance(definition.check_id, str) or not definition.check_id.strip()
                or not isinstance(definition.description, str) or not definition.description.strip()
                or definition.scope not in ("step", "task", "both") or not callable(handler)):
            raise ValueError("验收规则必须有唯一ID、描述、有效作用域及处理函数")
        if definition.check_id in self._checks:
            raise ValueError("验收规则 ID 重复")
        self._checks[definition.check_id] = (definition, handler)

    def list_definitions(self) -> list[CheckDefinition]:
        return [definition for definition, _ in self._checks.values()]

    def evaluate(self, context: VerificationContext, check_ids: list[str] | tuple[str, ...], *, scope: str):
        results = []
        for check_id in check_ids:
            try:
                definition, handler = self._checks[check_id]
                if definition.scope not in (scope, "both"):
                    raise ValueError("验收规则作用域不匹配")
                result = handler(deepcopy(context))
                known_steps = {s.step_id for s in context.plan.steps}
                if (not isinstance(result, CheckResult) or result.check_id != check_id
                        or not isinstance(result.status, VerificationStatus)
                        or not isinstance(result.detail, str) or not result.detail.strip()
                        or not set(result.affected_step_ids) <= known_steps):
                    raise ValueError("验收规则未返回有效结果")
            except Exception:
                result = CheckResult(check_id, VerificationStatus.UNVERIFIABLE,
                                     "验收规则不可用或返回非法结果；未视为通过")
            results.append(result)
        result_ids = ({context.step.step_id: context.candidate.artifact_id} if context.step else
                      {key: value.artifact_id for key, value in context.results.items()})
        return VerificationReport(scope, context.plan.revision, results,
                                  context.step.step_id if context.step else None, result_ids)

    def verify_step(self, task, plan, step, candidate, results):
        return self.evaluate(VerificationContext(task, plan, results, step, candidate),
                             step.completion_criteria, scope="step")

    def verify_task(self, task, plan, results):
        return self.evaluate(VerificationContext(task, plan, results), task.acceptance_checks, scope="task")

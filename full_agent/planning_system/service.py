from typing import Protocol

from ..core.control import OperationControl
from .models import CheckDefinition, Plan, PlanStep, StepResult, TaskSpec, VerificationReport


class PlanningService(Protocol):
    def create_plan(self, task: TaskSpec, capabilities: list[str], checks: list[CheckDefinition], *,
                    control: OperationControl) -> Plan: ...

    def next_step(self, plan: Plan) -> PlanStep | None:
        """选择依赖已满足的步骤；没有就绪步骤不等于任务完成。"""
        ...

    def revise_plan(self, task: TaskSpec, plan: Plan, feedback: dict, capabilities: list[str],
                    checks: list[CheckDefinition], *, invalidated_step_ids=(), control: OperationControl) -> Plan: ...


class VerificationService(Protocol):
    def list_definitions(self) -> list[CheckDefinition]: ...

    def verify_step(self, task: TaskSpec, plan: Plan, step: PlanStep, candidate: StepResult,
                    results: dict[str, StepResult]) -> VerificationReport: ...

    def verify_task(self, task: TaskSpec, plan: Plan,
                    results: dict[str, StepResult]) -> VerificationReport: ...

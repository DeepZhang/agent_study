from typing import Protocol

from ..core.models import SourceRef
from .models import Assessment, Plan, PlanStep


class PlanningService(Protocol):
    def create_plan(self, goal: str, capabilities: list[str]) -> Plan: ...

    def next_step(self, plan: Plan) -> PlanStep | None:
        """选择依赖已满足的步骤；没有就绪步骤不等于任务完成。"""
        ...

    def evaluate_step(self, step: PlanStep, evidence: list[SourceRef]) -> Assessment: ...

    def revise_plan(self, plan: Plan, assessment: Assessment) -> Plan:
        """保留已经完成的步骤和结果，只调整剩余计划。"""
        ...

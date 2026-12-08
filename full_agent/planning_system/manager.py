"""规划业务入口；模型提议步骤，程序管理依赖、版本和完成结果的复用。"""

from copy import deepcopy

from .errors import InvalidPlan
from .models import Plan, StepStatus
from .validation import dependent_closure, parse_plan, step_signature


class PlanningManager:
    def __init__(self, generator):
        self.generator = generator

    def create_plan(self, task, capabilities, checks, *, control) -> Plan:
        data = self.generator.generate(task, capabilities, checks, previous=None, feedback=None, control=control)
        return parse_plan(data, task, capabilities, checks)

    def next_step(self, plan: Plan):
        completed = {s.step_id for s in plan.steps if s.status == StepStatus.COMPLETED}
        return next((s for s in plan.steps if s.status == StepStatus.PENDING
                     and set(s.depends_on) <= completed), None)

    def revise_plan(self, task, plan, feedback, capabilities, checks, *, invalidated_step_ids=(), control) -> Plan:
        if not isinstance(feedback, dict) or not feedback:
            raise InvalidPlan("重新规划必须提供原因或失败证据")
        invalidated = dependent_closure(plan, set(invalidated_step_ids))
        data = self.generator.generate(task, capabilities, checks, previous=deepcopy(plan),
                                       feedback=deepcopy(feedback), control=control)
        revised = parse_plan(data, task, capabilities, checks)
        revised.revision = plan.revision + 1
        revised.change_reason = str(feedback.get("reason", "verification_feedback"))[:2000]
        old = {s.step_id: s for s in plan.steps}
        reusable = set()
        # 依赖发生变化或前置结果失效时，下游即使描述相同也必须重新执行和验证。
        while True:
            additions = set()
            for step in revised.steps:
                before = old.get(step.step_id)
                if (before and before.status == StepStatus.COMPLETED and step.step_id not in invalidated
                        and step_signature(before) == step_signature(step) and set(step.depends_on) <= reusable):
                    additions.add(step.step_id)
            if additions <= reusable:
                break
            reusable.update(additions)
        for step in revised.steps:
            if step.step_id in reusable:
                step.status = StepStatus.COMPLETED
                step.results = deepcopy(old[step.step_id].results)
        return revised

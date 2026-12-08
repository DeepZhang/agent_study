"""校验模型提出的计划；状态、版本与原始要求由程序决定。"""

from jsonschema import Draft202012Validator

from .errors import InvalidPlan
from .models import CheckDefinition, Plan, PlanStep, TaskSpec


STRINGS = {"type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": True}
PLAN_SCHEMA = {
    "type": "object", "required": ["steps"], "additionalProperties": False,
    "properties": {"steps": {
        "type": "array", "minItems": 1, "maxItems": 30,
        "items": {
            "type": "object", "additionalProperties": False,
            "required": ["step_id", "objective", "expected_output", "completion_criteria", "depends_on", "required_tools"],
            "properties": {
                "step_id": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$"},
                "objective": {"type": "string", "minLength": 1, "maxLength": 2000},
                "expected_output": {"type": "string", "minLength": 1, "maxLength": 2000},
                "completion_criteria": {**STRINGS, "minItems": 1},
                "depends_on": STRINGS, "required_tools": STRINGS,
            },
        },
    }},
}


def parse_plan(data: dict, task: TaskSpec, capabilities: list[str], checks: list[CheckDefinition]) -> Plan:
    if next(Draft202012Validator(PLAN_SCHEMA).iter_errors(data), None) is not None:
        raise InvalidPlan("计划结构不合法；必须提供步骤、依赖、产物、工具与验收规则，不能指定状态")
    ids = [s["step_id"] for s in data["steps"]]
    if len(set(ids)) != len(ids):
        raise InvalidPlan("步骤 ID 重复")
    step_checks = {c.check_id for c in checks if c.scope in ("step", "both")}
    task_checks = {c.check_id for c in checks if c.scope in ("task", "both")}
    if not set(task.acceptance_checks) <= task_checks:
        raise InvalidPlan("原始任务引用了未注册的整体验收规则")
    for step in data["steps"]:
        if not step["objective"].strip() or not step["expected_output"].strip():
            raise InvalidPlan("步骤目标和预期产物不能为空")
        if not set(step["depends_on"]) <= set(ids) or step["step_id"] in step["depends_on"]:
            raise InvalidPlan("步骤依赖不存在或引用自身")
        if not set(step["required_tools"]) <= set(capabilities):
            raise InvalidPlan("步骤需要未授权或不可用的工具")
        if not set(step["completion_criteria"]) <= step_checks:
            raise InvalidPlan("步骤引用了未注册或作用域不匹配的验收规则")
    resolved = set()
    while len(resolved) < len(ids):
        ready = {s["step_id"] for s in data["steps"] if set(s["depends_on"]) <= resolved}
        if ready <= resolved:
            raise InvalidPlan("计划存在循环依赖")
        resolved.update(ready)
    return Plan(task.goal, list(task.constraints), [PlanStep(**step) for step in data["steps"]])


def step_signature(step: PlanStep) -> tuple:
    return (step.objective, step.expected_output, tuple(sorted(step.completion_criteria)),
            tuple(sorted(step.depends_on)), tuple(sorted(step.required_tools)))


def dependent_closure(plan: Plan, step_ids: set[str]) -> set[str]:
    if not step_ids <= {s.step_id for s in plan.steps}:
        raise InvalidPlan("失效步骤不存在于当前计划")
    affected = set(step_ids)
    while True:
        expanded = affected | {s.step_id for s in plan.steps if affected.intersection(s.depends_on)}
        if expanded == affected:
            return affected
        affected = expanded

"""可组合的基础验收规则；复杂任务由入口注册自己的测试/证据检查函数。"""

from copy import deepcopy
import json

from .models import CheckResult, VerificationStatus


class ToolValueCheck:
    """检查真实工具的最后一次结果及候选文本；预期值由可信入口绑定。"""

    def __init__(self, check_id, tool_name, expected_data, *, expected_text=None, expected_arguments=None):
        self.check_id, self.tool_name = check_id, tool_name
        self.expected_data = deepcopy(expected_data)
        self.expected_text = expected_text
        self.expected_arguments = deepcopy(expected_arguments)

    def __call__(self, context):
        if context.step is not None:
            selected = {context.step.step_id: context.candidate}
        else:
            leaves = {s.step_id for s in context.plan.steps} - {d for s in context.plan.steps for d in s.depends_on}
            selected = {key: value for key, value in context.results.items() if key in leaves}
        passed = len(selected) == 1
        evidence = []
        for result in selected.values():
            calls = [t for t in result.tool_results if t.name == self.tool_name]
            if not calls:
                passed = False
                continue
            call = calls[-1]
            passed = passed and call.result.success and call.result.data == self.expected_data
            if self.expected_text is not None:
                passed = passed and result.content.strip() == self.expected_text
            if self.expected_arguments is not None:
                passed = passed and json.loads(call.arguments) == self.expected_arguments
            evidence.extend(result.evidence)
        return CheckResult(self.check_id, VerificationStatus.PASSED if passed else VerificationStatus.FAILED,
                           "工具结果与预期一致" if passed else "工具结果、调用参数或候选文本未满足预期",
                           evidence=evidence, affected_step_ids=[] if passed else list(selected))

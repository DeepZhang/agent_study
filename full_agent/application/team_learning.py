"""团队学习计划的研究证据与跨 Worker 产物验收，复用单 Agent 计划契约。"""

import json

from jsonschema import Draft202012Validator

from ..planning_system.models import CheckDefinition, CheckResult, VerificationStatus
from ..planning_system.verification import VerificationRegistry
from .learning import evidence_from_results, task_contract, validate_learning_plan

RESEARCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["evidence"],
    "properties": {"evidence": {"type": "array", "minItems": 3, "maxItems": 12, "items": {
        "type": "object", "additionalProperties": False,
        "required": ["chunk_id", "version_id", "section", "content"],
        "properties": {
            "chunk_id": {"type": "string", "minLength": 1, "maxLength": 100},
            "version_id": {"type": "string", "minLength": 1, "maxLength": 100},
            "section": {"type": "string", "maxLength": 300},
            "content": {"type": "string", "minLength": 8, "maxLength": 6000},
        },
    }}}
}


def validate_research_output(content, results, rag):
    from ..llm.client import ModelResponse
    from ..planning_system.planner import json_response
    if len(content) > 5500:
        raise ValueError("研究产物超过 5500 字符，请筛选较短且完整的原文片段")
    data = json_response(ModelResponse("completed", [], content))
    if next(Draft202012Validator(RESEARCH_SCHEMA).iter_errors(data), None):
        raise ValueError("研究产物结构错误，至少需要三条证据")
    actual = evidence_from_results(results)
    selected = set()
    for item in data["evidence"]:
        key = item["chunk_id"], item["version_id"]
        source = actual.get(key)
        if source is None or source["content"] != item["content"] or source["section"] != item["section"]:
            raise ValueError("研究产物包含工具结果中不存在的知识片段")
        current = rag.get_chunk(item["chunk_id"])
        if current.version_id != item["version_id"] or current.content != item["content"]:
            raise ValueError("研究片段已失效或版本发生变化")
        selected.add(key)
    if len(selected) < 3:
        raise ValueError("研究结果需要三条不同的实际知识片段")
    return data


def team_artifact_evidence(results):
    found = {}
    for result in results:
        for tool in result.tool_results:
            if tool.name != "read_team_artifact" or not tool.result.success:
                continue
            data = tool.result.data
            if not isinstance(data, dict) or not isinstance(data.get("content"), str):
                continue
            try:
                document = json.loads(data["content"])
            except (TypeError, ValueError):
                continue
            for item in document.get("evidence", []) if isinstance(document, dict) else ():
                if isinstance(item, dict) and all(isinstance(item.get(key), str)
                        for key in ("chunk_id", "version_id", "content")):
                    found[(item["chunk_id"], item["version_id"])] = item
    return found


def create_research_verifier(rag):
    registry = VerificationRegistry()

    def check(context):
        try:
            candidate = context.candidate
            if candidate is None:
                leaves = [step for step in context.plan.steps
                          if not any(step.step_id in child.depends_on for child in context.plan.steps)]
                if len(leaves) != 1:
                    raise ValueError("研究任务必须有唯一最终步骤")
                candidate = context.results[leaves[0].step_id]
            validate_research_output(candidate.content, [candidate], rag)
            return CheckResult("team_research_complete", VerificationStatus.PASSED,
                               "至少三条研究证据来自实际检索且版本有效")
        except Exception as error:
            detail = str(error) if isinstance(error, ValueError) else "研究证据不可访问"
            return CheckResult("team_research_complete", VerificationStatus.FAILED, detail,
                affected_step_ids=[context.step.step_id] if context.step else list(context.results))

    registry.register(CheckDefinition("team_research_complete",
        "至少三条不同证据须来自成功的 RAG 工具调用，且仍属于有效文档版本。", "both"), check)
    return registry


def create_team_plan_verifier(rag, memory, user_id):
    registry = VerificationRegistry()

    def check(context, *, task_scope):
        check_id = "learning_task_complete" if task_scope else "learning_step_valid"
        affected = list(context.results) if task_scope else [context.step.step_id]
        try:
            contract = task_contract(context.task)
            profile = memory.get(user_id, contract["profile_ref"]["memory_id"])
            if not profile.active or profile.version_id != contract["profile_ref"]["version_id"]:
                raise ValueError("学习档案已失效或变更")
            if task_scope:
                dependencies = {key for step in context.plan.steps for key in step.depends_on}
                leaves = [step for step in context.plan.steps if step.step_id not in dependencies]
                if len(leaves) != 1:
                    raise ValueError("计划任务必须有唯一最终步骤")
                candidate = context.results[leaves[0].step_id]
            else:
                candidate = context.candidate
            evidence = team_artifact_evidence([candidate])
            if len(evidence) < 3:
                raise ValueError("计划任务必须读取研究 Worker 的有效依赖产物")
            calculated = [tool.result.data.get("result") for tool in candidate.tool_results
                          if tool.name == "calculate" and tool.result.success
                          and isinstance(tool.result.data, dict)]
            if contract["profile"]["daily_minutes"] not in calculated:
                raise ValueError("每日时长计算器调用缺少真实结果")
            validate_learning_plan(candidate.content, context.task, [candidate], rag,
                                   supplied_evidence=evidence.values())
            return CheckResult(check_id, VerificationStatus.PASSED,
                               "读取依赖研究产物，且计划、时间、档案与引文均有效")
        except Exception as error:
            detail = str(error) if isinstance(error, ValueError) else "档案或引用不可访问，验收未通过"
            return CheckResult(check_id, VerificationStatus.FAILED, detail, affected_step_ids=affected)

    registry.register(CheckDefinition("learning_step_valid",
        "最终步骤须读取 Team 依赖证据、运行时间计算器，并满足学习计划及原文引用规则。"),
        lambda context: check(context, task_scope=False))
    registry.register(CheckDefinition("learning_task_complete",
        "Team 最终计划必须基于已验收研究产物，符合当前档案和知识库来源。", "task"),
        lambda context: check(context, task_scope=True))
    return registry

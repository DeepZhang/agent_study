"""学习计划场景：可信任务契约、记忆适配与独立验收。"""

from dataclasses import asdict, dataclass
import json
import math
from time import time

from jsonschema import Draft202012Validator

from ..context_system.models import ContextItem
from ..memory_system.policy import AutomaticMemory
from ..planning_system.models import CheckDefinition, CheckResult, TaskSpec, VerificationStatus
from ..planning_system.verification import VerificationRegistry
from ..runtime.models import RunLimits

PROFILE_KEY = "learning.profile"
CONTRACT_PREFIX = "learning_contract_v1:"
DEFAULT_QUESTION = "结合已有学习进度，根据知识库生成三天 Agent 学习计划，遵守我的每日时间限制，并引用原文。"

CITATION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["chunk_id", "version_id", "quote"],
    "properties": {name: {"type": "string", "minLength": 1, "maxLength": size}
                   for name, size in (("chunk_id", 100), ("version_id", 100), ("quote", 600))},
}
CITATION_SCHEMA["properties"]["quote"]["minLength"] = 8
PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "profile_ref", "days"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
        "profile_ref": {
            "type": "object", "additionalProperties": False,
            "required": ["memory_id", "version_id"],
            "properties": {key: {"type": "string", "minLength": 1}
                           for key in ("memory_id", "version_id")},
        },
        "days": {"type": "array", "minItems": 3, "maxItems": 3, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["day", "topic", "activities", "citations"],
            "properties": {
                "day": {"type": "integer", "minimum": 1, "maximum": 3},
                "topic": {"type": "string", "minLength": 1, "maxLength": 80},
                "activities": {"type": "array", "minItems": 1, "maxItems": 8, "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["description", "minutes"],
                    "properties": {
                        "description": {"type": "string", "minLength": 1, "maxLength": 500},
                        "minutes": {"type": "integer", "minimum": 1, "maximum": 480},
                    },
                }},
                "citations": {"type": "array", "minItems": 1, "maxItems": 5,
                              "items": CITATION_SCHEMA},
            },
        }},
    },
}


@dataclass(frozen=True)
class LearningProfile:
    completed_topics: tuple[str, ...] = ()
    daily_minutes: int = 60

    def __post_init__(self):
        if (not isinstance(self.completed_topics, (tuple, list)) or len(self.completed_topics) > 30
                or any(not isinstance(t, str) or not t.strip() or len(t) > 80
                       for t in self.completed_topics)):
            raise ValueError("已学主题须为不超过 30 个非空短字符串的列表")
        topics = tuple(t.strip() for t in self.completed_topics)
        if len({t.casefold() for t in topics}) != len(topics):
            raise ValueError("已学主题不能重复")
        if type(self.daily_minutes) is not int or not 1 <= self.daily_minutes <= 480:
            raise ValueError("每日学习时间须为 1~480 分钟的整数")
        object.__setattr__(self, "completed_topics", topics)


def task_contract(task):
    values = [item[len(CONTRACT_PREFIX):] for item in task.constraints
              if item.startswith(CONTRACT_PREFIX)]
    if len(values) != 1:
        raise ValueError("缺少唯一的学习任务契约")
    contract = json.loads(values[0])
    if contract["version"] != 1 or contract["mode"] not in ("offline", "live"):
        raise ValueError("不支持的任务版本或执行模式")
    LearningProfile(**contract["profile"])
    RunLimits(**contract["limits"])
    if (type(contract["deadline_at"]) not in (int, float)
            or not math.isfinite(contract["deadline_at"])):
        raise ValueError("任务截止时间无效")
    return contract


def create_learning_task(question, profile_record, limits, mode):
    if not isinstance(question, str) or not question.strip() or len(question) > 4000:
        raise ValueError("任务描述须为 1~4000 字符")
    profile = LearningProfile(**profile_record.value)
    contract = {
        "version": 1, "mode": mode, "limits": asdict(limits), "profile": asdict(profile),
        "deadline_at": time() + limits.max_seconds,
        "profile_ref": {"memory_id": profile_record.memory_id,
                        "version_id": profile_record.version_id},
    }
    return TaskSpec(question, ("learning_task_complete",), (
        "本场景固定生成三天学习计划；三天主题互不重复，且不与 completed_topics 完全重复。",
        "每天活动分钟数之和等于已确认档案 daily_minutes；临时要求与档案冲突时等待澄清。",
        "先实际检索知识库，再生成计划。每条引用须有 chunk_id、version_id 和原文 quote。",
        "最终叶子步骤的 content 为符合以下 schema 的 JSON 字符串："
        + json.dumps(PLAN_SCHEMA, ensure_ascii=False),
        CONTRACT_PREFIX + json.dumps(contract, ensure_ascii=False),
    ))


class LearningContext(AutomaticMemory):
    """精确召回任务固定的档案版本，其他候选继续复用自动记忆策略。"""

    def recall_for_execution(self, context, task, step, *, feedback=None):
        ref = task_contract(task)["profile_ref"]
        record = self.memory.get(context.user_id, ref["memory_id"])
        if not record.active or record.version_id != ref["version_id"]:
            raise ValueError("学习档案已变更或遗忘，请重新提交任务")
        selected = super().recall_for_execution(context, task, step, feedback=feedback)
        selected = [item for item in selected
                    if item.item_id != f"memory:{record.memory_id}:{record.version_id}"]
        selected.insert(0, ContextItem(
            f"learning-profile:{record.memory_id}:{record.version_id}", "memory",
            {"memory_id": record.memory_id, "version_id": record.version_id,
             "content": record.content, "value": record.value}, record.source,
            priority=1, required=True, trust_level="external_data", source_version=record.version_id,
        ))
        return selected


def evidence_from_results(results):
    """仅使用执行器保存的真实工具结果，不采信模型在 content 中声明的证据。"""
    found = {}
    for result in results:
        for tool in result.tool_results:
            if tool.name not in ("search_knowledge", "get_knowledge_chunk") or not tool.result.success:
                continue
            if not isinstance(tool.result.data, dict):
                continue
            for item in tool.result.data.get("evidence", []):
                if isinstance(item, dict) and all(isinstance(item.get(key), str)
                        for key in ("chunk_id", "version_id", "content")):
                    found[(item["chunk_id"], item["version_id"])] = item
    return found


def learning_result_context(result):
    """依赖结果的有界投影；去掉重复原始工具载荷，完整结果仍保存在检查点。"""
    evidence = list(evidence_from_results([result]).values())
    previews = [{key: item.get(key, "") for key in
                 ("chunk_id", "version_id", "section", "source")}
                | {"content": item["content"][:1200],
                   "content_truncated": len(item["content"]) > 1200}
                for item in evidence[:8]]
    return {"artifact_id": result.artifact_id,
            "content": "检索原文见 evidence 字段" if evidence else result.content[:6000],
            "content_truncated": not evidence and len(result.content) > 6000,
            "evidence": previews, "omitted_evidence_count": max(0, len(evidence) - len(previews)),
            "notice": "这是供模型阅读的结果投影；完整记录已持久化，需要更多原文时调用 get_knowledge_chunk。"}


def dependency_results(context):
    by_id = {step.step_id: step for step in context.plan.steps}
    pending, visited = list(context.step.depends_on), set()
    while pending:
        key = pending.pop()
        if key not in visited:
            visited.add(key)
            pending.extend(by_id[key].depends_on)
    return [context.results[key] for key in visited if key in context.results]


def validate_learning_plan(content, task, results, rag, *, supplied_evidence=()):
    from ..llm.client import ModelResponse
    from ..planning_system.planner import json_response
    data = json_response(ModelResponse("completed", [], content))
    if next(Draft202012Validator(PLAN_SCHEMA).iter_errors(data), None):
        raise ValueError("计划结构不符合三天学习计划 schema")
    contract = task_contract(task)
    if data["profile_ref"] != contract["profile_ref"]:
        raise ValueError("未引用当前任务固定的学习档案版本")
    if [day["day"] for day in data["days"]] != [1, 2, 3]:
        raise ValueError("天数必须依次为 1、2、3")
    topics = [day["topic"].strip().casefold() for day in data["days"]]
    completed = {t.casefold() for t in contract["profile"]["completed_topics"]}
    if not all(topics) or len(set(topics)) != 3 or set(topics) & completed:
        raise ValueError("三天主题须互不重复，且不能重复已学主题")
    evidence = evidence_from_results(results)
    evidence.update({(item["chunk_id"], item["version_id"]): item for item in supplied_evidence})
    for day, topic in zip(data["days"], topics):
        if any(not activity["description"].strip() for activity in day["activities"]):
            raise ValueError("活动说明不能为空白")
        if sum(a["minutes"] for a in day["activities"]) != contract["profile"]["daily_minutes"]:
            raise ValueError("每日活动总时间与已确认档案不一致")
        for citation in day["citations"]:
            item = evidence.get((citation["chunk_id"], citation["version_id"]))
            if item is None:
                raise ValueError("引用不在本步或依赖步骤的真实检索结果中")
            actual = rag.get_chunk(citation["chunk_id"])
            if actual.version_id != citation["version_id"] or actual.content != item["content"]:
                raise ValueError("引用已更新、删除或内容不一致")
            if not citation["quote"].strip() or citation["quote"] not in actual.content:
                raise ValueError("引用原文与实际片段不匹配")
            if topic not in (actual.section + "\n" + actual.content).casefold():
                raise ValueError("引用片段未提及本日主题")
    return data


def create_learning_verifier(rag, memory, user_id):
    registry = VerificationRegistry()

    def check(context, task_scope):
        check_id = "learning_task_complete" if task_scope else "learning_step_valid"
        affected = list(context.results) if task_scope else [context.step.step_id]
        try:
            ref = task_contract(context.task)["profile_ref"]
            profile = memory.get(user_id, ref["memory_id"])
            if not profile.active or profile.version_id != ref["version_id"]:
                raise ValueError("学习档案已失效或变更，请重新提交任务")
            if task_scope:
                dependencies = {key for step in context.plan.steps for key in step.depends_on}
                leaves = [step for step in context.plan.steps if step.step_id not in dependencies]
                if len(leaves) != 1 or "learning_step_valid" not in leaves[0].completion_criteria:
                    raise ValueError("必须有唯一最终步骤，并使用 learning_step_valid 验收")
                validate_learning_plan(context.results[leaves[0].step_id].content,
                                       context.task, context.results.values(), rag)
            else:
                candidate = context.candidate
                is_leaf = not any(context.step.step_id in step.depends_on for step in context.plan.steps)
                if is_leaf:
                    validate_learning_plan(candidate.content, context.task,
                                           [*dependency_results(context), candidate], rag)
                elif not evidence_from_results([candidate]):
                    raise ValueError("中间步骤须通过工具实际检索到非空知识库证据")
            return CheckResult(check_id, VerificationStatus.PASSED,
                               "产物、时间、进度与引用通过程序校验")
        except Exception as error:
            detail = str(error) if isinstance(error, ValueError) else "档案或引用不可访问，验收未通过"
            return CheckResult(check_id, VerificationStatus.FAILED, detail, affected_step_ids=affected)

    registry.register(CheckDefinition("learning_step_valid",
        "中间步骤须实际检索非空知识库证据；最终叶子步骤输出契约 schema 的三天计划，检查时间、进度和引用。"),
        lambda context: check(context, False))
    registry.register(CheckDefinition("learning_task_complete",
        "唯一最终步骤为三天计划，引用实际检索到且当前有效的原文，符合档案和每日时间。", "task"),
        lambda context: check(context, True))
    return registry

"""离线脚本模型明确替代 LLM；检索、记忆、工具、上下文和验收均实际执行。"""

import json
from pathlib import Path
from uuid import uuid4

from ..llm.client import ModelResponse
from .learning import LearningProfile

TOPICS = ("工具调用", "记忆系统", "规划与推理", "RAG", "上下文工程")


def text_response(data):
    text = json.dumps(data, ensure_ascii=False)
    return ModelResponse("completed", [{"type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": text}]}], text)


class LearningDemonstrationModel:
    """无网络、无模型推理；根据真实工具结果组装教学产物。"""

    def __init__(self):
        self.calls = 0

    def respond(self, request):
        self.calls += 1
        messages = []
        for item in request["input"]:
            if item.get("role") == "user" and isinstance(item.get("content"), str):
                try:
                    messages.append(json.loads(item["content"]))
                except ValueError:
                    continue
        data = next(item for item in messages if "output_schema" in item)
        if "previous_plan" in data:
            return text_response({"steps": [
                {"step_id": "research", "objective": "检索 Agent 学习资料并保留来源",
                 "expected_output": "来自实际工具结果的知识片段", "depends_on": [],
                 "completion_criteria": ["learning_step_valid"],
                 "required_tools": ["search_knowledge", "get_knowledge_chunk"]},
                {"step_id": "compose", "objective": "结合学习档案生成三天学习计划",
                 "expected_output": "满足任务 schema 的 JSON 学习计划", "depends_on": ["research"],
                 "completion_criteria": ["learning_step_valid"], "required_tools": ["calculate"]},
            ]})
        outputs = [json.loads(item["output"]) for item in request["input"]
                   if item.get("type") == "function_call_output"]
        if data["step"]["step_id"] == "research":
            if not outputs:
                return ModelResponse("completed", [{"type": "function_call", "call_id": str(uuid4()),
                    "name": "search_knowledge", "arguments": json.dumps({"query": topic, "limit": 3})}
                    for topic in TOPICS])
            evidence = {}
            for output in outputs:
                if output.get("success"):
                    for item in output["data"].get("evidence", []):
                        evidence[item["chunk_id"]] = item
            return self._verify({"evidence": list(evidence.values())})
        profile = next(item["content"] for item in messages
                       if item.get("context_kind") == "memory" and "value" in item.get("content", {}))
        minutes = profile["value"]["daily_minutes"]
        if not outputs:
            return ModelResponse("completed", [{"type": "function_call", "call_id": str(uuid4()),
                "name": "calculate", "arguments": json.dumps({"operation": "add", "a": minutes // 3,
                                                                "b": minutes - minutes // 3})}])
        if not outputs[-1].get("success") or outputs[-1]["data"]["result"] != minutes:
            raise ValueError("真实计算器没有返回预期的每日时间")
        evidence = []
        for result in data["verified_previous_results"].values():
            evidence.extend(result["evidence"])
        completed = {t.casefold() for t in profile["value"]["completed_topics"]}
        days = []
        for topic in TOPICS:
            if topic.casefold() in completed:
                continue
            item = next((item for item in evidence if topic.casefold()
                         in (item["section"] + item["content"]).casefold()), None)
            if item is None:
                continue
            reading = max(1, minutes // 3)
            activities = [{"description": f"阅读 {topic} 资料并整理接口与数据流", "minutes": reading}]
            if minutes > reading:
                activities.append({"description": f"实现 {topic} 的最小例子并验证结果", "minutes": minutes - reading})
            days.append({"day": len(days) + 1, "topic": topic, "activities": activities,
                         "citations": [{"chunk_id": item["chunk_id"], "version_id": item["version_id"],
                                        "quote": item["content"][:180]}]})
            if len(days) == 3:
                break
        if len(days) < 3:
            return text_response({"action": "waiting_user", "content": "", "invalidated_step_ids": [],
                                  "reason": "知识库不足以安排三个未学主题，请补充资料或调整已学主题"})
        return self._verify({"summary": "依据已确认学习档案，安排三个未学主题；离线脚本模型演示。",
                             "profile_ref": {key: profile[key] for key in ("memory_id", "version_id")},
                             "days": days})

    @staticmethod
    def _verify(content):
        return text_response({"action": "verify", "content": json.dumps(content, ensure_ascii=False),
                              "reason": "", "invalidated_step_ids": []})


def seed_demo(application):
    """仅由显式 demo 命令调用；示例资料和示例档案写入独立 demo 数据目录。"""
    for path in sorted((Path(__file__).resolve().parent / "knowledge").glob("*.md")):
        report = application.ingest(path)
        if report.status != "published":
            raise RuntimeError("示例知识库索引未发布")
    if not application.memory.recall(application.user_id, "", 1, kind="profile", fact_key="learning.profile"):
        application.remember_profile(LearningProfile(("工具调用",), 60))

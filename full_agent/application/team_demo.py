"""团队学习计划的离线脚本模型；通过真实消息、依赖产物和工具协作。"""

from copy import deepcopy
import json
from uuid import uuid4

from ..llm.client import ModelResponse
from .demo import LearningDemonstrationModel, TOPICS, text_response


class TeamLearningDemonstrationModel(LearningDemonstrationModel):
    def __init__(self, role):
        super().__init__()
        self.role = role

    @staticmethod
    def _call(name, arguments):
        return {"type": "function_call", "call_id": str(uuid4()), "name": name,
                "arguments": json.dumps(arguments, ensure_ascii=False)}

    def respond(self, request):
        self.calls += 1
        messages = []
        for item in request["input"]:
            if item.get("role") == "user" and isinstance(item.get("content"), str):
                try:
                    messages.append(json.loads(item["content"]))
                except ValueError:
                    pass
        data = next(item for item in messages if "output_schema" in item)
        if "previous_plan" in data:
            research = self.role == "research"
            return text_response({"steps": [{
                "step_id": self.role,
                "objective": "检索并导出真实知识证据" if research else "读取研究产物，生成三天学习计划",
                "expected_output": "研究证据 JSON" if research else "符合任务 schema 的学习计划 JSON",
                "completion_criteria": ["team_research_complete" if research else "learning_step_valid"],
                "depends_on": [],
                "required_tools": ["search_knowledge"] if research else ["read_team_artifact", "calculate"],
            }]})
        calls = {item["call_id"]: item for item in request["input"] if item.get("type") == "function_call"}
        outputs = [(calls[item["call_id"]]["name"], json.loads(item["output"]))
                   for item in request["input"] if item.get("type") == "function_call_output"]
        if self.role == "research":
            if not outputs:
                return ModelResponse("completed", [self._call("search_knowledge", {"query": topic, "limit": 3})
                                                    for topic in TOPICS])
            found = {}
            for _, output in outputs:
                if output.get("success"):
                    for item in output["data"].get("evidence", []):
                        found[item["chunk_id"]] = {key: item[key] for key in
                                                  ("chunk_id", "version_id", "section", "content")}
            return self._verify({"evidence": list(found.values())})
        reads = [output["data"] for name, output in outputs
                 if name == "read_team_artifact" and output.get("success")]
        if not reads:
            dependency = next(item["content"] for item in messages if item.get("context_kind") == "dependency")
            return ModelResponse("completed", [self._call("read_team_artifact",
                                 {"artifact_id": dependency["artifact_id"], "limit": 6000})])
        if reads[-1].get("next_offset") is not None:
            raise ValueError("教学研究产物超过单页限制")
        evidence = json.loads(reads[-1]["content"])["evidence"]
        profile = next(item["content"] for item in messages
                       if item.get("context_kind") == "memory" and "value" in item.get("content", {}))
        if not any(name == "calculate" for name, _ in outputs):
            minutes = profile["value"]["daily_minutes"]
            return ModelResponse("completed", [self._call("calculate", {"operation": "add",
                                 "a": minutes // 3, "b": minutes - minutes // 3})])
        # 重用单 Agent 的示例排课方法，输入仍来自本轮真实工具返回。
        adapted = deepcopy(request)
        data["step"]["step_id"] = "compose"
        data["verified_previous_results"] = {"research": {"evidence": evidence}}
        adapted["input"] = [{"role": "user", "content": json.dumps(data, ensure_ascii=False)}]
        adapted["input"].append({"role": "user", "content": json.dumps(
            {"context_kind": "memory", "content": profile}, ensure_ascii=False)})
        calculated = next(output for name, output in outputs if name == "calculate")
        adapted["input"].append({"type": "function_call_output", "call_id": "demo-adapter",
                                 "output": json.dumps(calculated)})
        return super().respond(adapted)

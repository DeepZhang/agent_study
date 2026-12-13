"""两个计算 Worker 并行工作，汇总 Worker 读取产物后独立验收；默认离线。"""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..config import load_config
from ..llm.client import ModelResponse
from ..planning_system.__main__ import text_response
from ..planning_system.checks import ToolValueCheck
from ..planning_system.factory import create_planning_service
from ..planning_system.models import CheckDefinition, CheckResult, TaskSpec, VerificationStatus
from ..planning_system.verification import VerificationRegistry
from ..runtime.agent import Agent, AgentServices
from ..runtime.execution import ModelStepExecutor
from ..runtime.models import RunLimits
from ..tool_system.builtin.calculator import CALCULATOR_SPEC, calculate
from ..tool_system.executor import ToolExecutor
from ..tool_system.policy import ToolPolicy
from .factory import create_team_service
from .models import AgentDescriptor, AgentTask
from .registry import AgentRegistry


def _dependency_ids(value):
    """仅供脚本模型读取 ContextSystem 已组装的资料，不访问共享 store。"""
    found = set()
    if isinstance(value, dict):
        if "artifact_id" in value and "preview" in value:
            found.add(value["artifact_id"])
        for child in value.values():
            found.update(_dependency_ids(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_dependency_ids(child))
    elif isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return found
        if isinstance(decoded, (dict, list)):
            found.update(_dependency_ids(decoded))
    return found


class TeamDemoModel:
    """离线确定性模型，真实执行规划解析、工具、上下文、消息、检查点及验收。"""

    def __init__(self, kind):
        self.kind = kind
        self.model = "offline-team-demo"

    def respond(self, request):
        initial = json.loads(request["input"][0]["content"])
        if "previous_plan" in initial:
            tools = ["calculate"]
            if self.kind == "combine":
                tools.append("read_team_artifact")
            return text_response({"steps": [{"step_id": "compute", "objective": initial["task"]["goal"],
                "completion_criteria": ["value_ok"], "depends_on": [], "required_tools": tools,
                "expected_output": "真实计算结果的数字文本"}]})
        calls = {item["call_id"]: item for item in request["input"] if item.get("type") == "function_call"}
        outputs = [item for item in request["input"] if item.get("type") == "function_call_output"]
        values, read_ids = [], set()
        for item in outputs:
            result = json.loads(item["output"])
            call = calls[item["call_id"]]
            if call["name"] == "calculate":
                return text_response({"action": "verify", "content": str(result["data"]["result"]),
                                      "reason": "", "invalidated_step_ids": []})
            values.append(float(result["data"]["content"]))
            read_ids.add(result["data"]["artifact_id"])
        if self.kind == "combine":
            unread = _dependency_ids(request) - read_ids
            if unread:
                name, arguments = "read_team_artifact", {"artifact_id": sorted(unread)[0]}
            else:
                if len(values) != 2:
                    raise ValueError("汇总步骤必须获得两个真实依赖产物")
                name, arguments = "calculate", {"operation": "add", "a": values[0], "b": values[1]}
        else:
            name = "calculate"
            arguments = ({"operation": "add", "a": 12, "b": 8} if self.kind == "sum"
                         else {"operation": "multiply", "a": 7, "b": 6})
        return ModelResponse("completed", [{"type": "function_call", "call_id": str(uuid4()),
            "name": name, "arguments": json.dumps(arguments)}])


def example_registry(model_factory=None):
    registry = AgentRegistry()
    for kind, expected in (("sum", 20), ("product", 42), ("combine", 62)):
        def factory(kind=kind, expected=expected):
            model = model_factory(kind) if model_factory else TeamDemoModel(kind)
            tools = ToolExecutor(policy=ToolPolicy(frozenset({"calculate"})))
            tools.register(CALCULATOR_SPEC, calculate)
            verifier = VerificationRegistry()
            for check_id, scope in (("value_ok", "step"), ("task_ok", "task")):
                value_check = ToolValueCheck(check_id, "calculate", {"result": expected})

                def check(context, value_check=value_check, check_id=check_id):
                    report = value_check(context)
                    results = [context.candidate] if context.candidate is not None else context.results.values()
                    if kind == "combine":
                        read_ids = {tool.result.data["artifact_id"] for result in results
                                    for tool in result.tool_results if tool.name == "read_team_artifact"
                                    and tool.result.success}
                        if len(read_ids) != 2:
                            return CheckResult(check_id, VerificationStatus.FAILED, "必须真实读取两份依赖产物")
                    return report

                verifier.register(CheckDefinition(check_id, f"真实计算器结果必须为 {expected}", scope),
                                  check)
            return Agent(AgentServices(create_planning_service(model), ModelStepExecutor(model, tools), verifier))
        registry.register(AgentDescriptor(kind + "-worker", kind, frozenset({kind}),
                                          tool_names=frozenset({"calculate"})), factory)
    return registry


def example_tasks():
    limits = RunLimits(max_model_calls=10, max_tool_calls=8, max_seconds=90)
    return [AgentTask("sum", TaskSpec("用计算器求12加8，输出数字", ("task_ok",)), "sum", {"sum"},
                      allowed_tools={"calculate"}, limits=limits),
            AgentTask("product", TaskSpec("用计算器求7乘6，输出数字", ("task_ok",)), "product", {"product"},
                      allowed_tools={"calculate"}, limits=limits),
            AgentTask("combine", TaskSpec("先读取两个直接依赖产物，再用计算器求和，输出数字", ("task_ok",)),
                      "combine", {"combine"}, allowed_tools={"calculate"},
                      depends_on=("sum", "product"), limits=limits)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="使用根配置真实模型，可能产生费用")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    model_factory = None
    if args.live:
        from ..llm.responses import ResponsesModelClient
        config = load_config(args.config) if args.config else load_config()
        model_factory = lambda kind: ResponsesModelClient(config)
    print("真实模型模式" if args.live else "离线脚本模型；真实 MessageBus、工具、上下文与 Runtime 验收")
    with TemporaryDirectory(prefix="team-demo-") as directory:
        coordinator = create_team_service(directory, example_registry(model_factory))
        try:
            team_id = coordinator.submit(example_tasks(), user_id="learner", session_id="demo")
            result = coordinator.run(team_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            print("结果消息关联：", [(message["task_id"], message["correlation_id"])
                                     for message in coordinator.bus.results(team_id)])
            if result["status"] != "completed":
                raise SystemExit(1)
        finally:
            coordinator.store.close()


if __name__ == "__main__":
    main()

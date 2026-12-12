"""默认离线使用明确的脚本模型及真实计算器，演示修复与重新规划；--live 才请求模型。"""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..config import MemoryConfig, ContextConfig, load_config, load_context_config
from ..core.models import ExecutionContext
from ..llm.client import ModelResponse
from ..memory_system.factory import create_memory_service
from ..runtime.agent import Agent, AgentServices
from ..runtime.execution import ModelStepExecutor
from ..runtime.models import AgentState, RunStatus
from ..tool_system.builtin.calculator import CALCULATOR_SPEC, calculate
from ..tool_system.executor import ToolExecutor
from ..tool_system.policy import ToolPolicy
from .checks import ToolValueCheck
from .factory import create_planning_service
from .models import CheckDefinition, CheckResult, TaskSpec, VerificationStatus
from .verification import VerificationRegistry


def example_plan(*, revised=False):
    return {"steps": [
        {"step_id": "sum", "objective": "计算12加8", "expected_output": "20",
         "completion_criteria": ["sum_is_20"], "depends_on": [], "required_tools": ["calculate"]},
        {"step_id": "total", "objective": "使用已验证的和乘以3" if revised else "计算后续乘法",
         "expected_output": "60", "completion_criteria": ["total_is_60"],
         "depends_on": ["sum"], "required_tools": ["calculate"]},
    ]}


def text_response(data):
    text = json.dumps(data, ensure_ascii=False)
    return ModelResponse("completed", [{"type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": text}]}], text)


class DemonstrationModel:
    """仅供离线教学：脚本响应不是实际 LLM 推理；工具与验收过程都真实运行。"""

    def __init__(self):
        self.replanned = False

    def respond(self, request):
        data = json.loads(request["input"][0]["content"])
        if "output_schema" in data and "previous_plan" in data:
            self.replanned = data["previous_plan"] is not None
            return text_response(example_plan(revised=self.replanned))
        last = request["input"][-1]
        if last.get("type") == "function_call_output":
            value = json.loads(last["output"])["data"]["result"]
            return text_response({"action": "verify", "content": str(value), "reason": "", "invalidated_step_ids": []})
        if data["step"]["step_id"] == "total" and not self.replanned:
            return text_response({"action": "replan", "content": "", "invalidated_step_ids": [],
                                  "reason": "离线教学：补充乘法步骤使用已验证结果的说明"})
        if data["step"]["step_id"] == "sum":
            arguments = {"operation": "add", "a": 12, "b": 8 if data["phase"] == "fix" else 7}
        else:
            arguments = {"operation": "multiply", "a": 20, "b": 3}
        return ModelResponse("completed", [{"type": "function_call", "call_id": str(uuid4()),
            "name": "calculate", "arguments": json.dumps(arguments)}])


def create_example_verifier():
    verifier = VerificationRegistry()
    for check_id, description, data, arguments, scope in (
        ("sum_is_20", "真实执行12加8，产物为20", 20, {"operation": "add", "a": 12, "b": 8}, "step"),
        ("total_is_60", "真实执行20乘3，产物为60", 60, {"operation": "multiply", "a": 20, "b": 3}, "step"),
    ):
        verifier.register(CheckDefinition(check_id, description, scope),
                          ToolValueCheck(check_id, "calculate", {"result": data}, expected_text=str(data),
                                         expected_arguments=arguments))
    total_check = ToolValueCheck("task_complete", "calculate", {"result": 60}, expected_text="60",
                                expected_arguments={"operation": "multiply", "a": 20, "b": 3})

    def task_check(context):
        report = total_check(context)
        trace = [tool for result in context.results.values() for tool in result.tool_results]
        addition = [i for i, tool in enumerate(trace) if tool.name == "calculate" and tool.result.success
                    and json.loads(tool.arguments) == {"operation": "add", "a": 12, "b": 8}
                    and tool.result.data == {"result": 20}]
        multiplication = [i for i, tool in enumerate(trace) if tool.name == "calculate" and tool.result.success
                          and json.loads(tool.arguments) == {"operation": "multiply", "a": 20, "b": 3}]
        if not addition or not multiplication or min(addition) >= max(multiplication):
            return CheckResult("task_complete", VerificationStatus.FAILED,
                               "缺少先加法、后乘法的真实调用证据", affected_step_ids=list(context.results))
        return report

    verifier.register(CheckDefinition("task_complete", "先真实计算12加8，再真实计算20乘3，最终文本为60", "task"), task_check)
    return verifier


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="显式使用根配置的真实 Responses API，可能产生费用")
    parser.add_argument("--config", type=Path, help="真实模型配置文件；默认根目录 config.json")
    args = parser.parse_args()
    context_config = ContextConfig()
    if args.live:
        from ..llm.responses import ResponsesModelClient
        model = ResponsesModelClient(load_config(args.config) if args.config else load_config())
        context_config = load_context_config(args.config) if args.config else load_context_config()
        print("使用真实 Responses API；任务为先计算12加8，再将结果乘以3。")
    else:
        model = DemonstrationModel()
        print("离线教学模式：脚本模型，真实计算器与验收；主动演示一次修复和重新规划。")
    tools = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"calculate"})))
    tools.register(CALCULATOR_SPEC, calculate)
    with TemporaryDirectory(prefix="agent-planning-demo-") as directory:
        config = MemoryConfig(database_path=Path(directory)/"memory.sqlite3", semantic_enabled=False)
        with create_memory_service(config) as memory:
            services = AgentServices(create_planning_service(model), ModelStepExecutor(model, tools),
                                     create_example_verifier(), memory=memory,context_config=context_config)
            state = AgentState(ExecutionContext("learner", str(uuid4()), str(uuid4())),
                               TaskSpec("先计算12加8，再把上一步结果乘以3", ("task_complete",)))
            Agent(services).run(state)
            print("阶段：", " → ".join(state.transitions))
            for attempt in state.attempts:
                outcome = "通过" if attempt.verification and attempt.verification.passed else "需修复/重规划"
                print(f"计划v{attempt.plan_revision} / {attempt.step_id} / {attempt.phase}：{attempt.result.content!r}，{outcome}")
            print("计划版本：", [p.revision for p in state.plan_history])
            print("计数：", {"model": state.model_call_count, "tool": state.tool_call_count, "fix": state.fix_count,
                              "replan": state.replan_count})
            print("结束：", state.status.value, state.stop_reason, "最终产物：", state.final_answer)
            if state.status != RunStatus.COMPLETED:
                raise SystemExit(1)


if __name__ == "__main__":
    main()

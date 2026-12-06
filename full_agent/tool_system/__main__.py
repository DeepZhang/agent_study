"""离线演示：用模拟的工具调用项展示整个执行链，不调用模型。"""

import json

from ..core.models import AgentEvent, ExecutionContext
from .adapters import from_responses_call, to_responses_output, to_responses_tool
from .builtin.calculator import CALCULATOR_SPEC, calculate
from .executor import ToolExecutor
from .policy import ToolPolicy


class ConsoleEvents:
    def emit(self, event: AgentEvent) -> None:
        print("事件:", json.dumps({"name": event.name, **event.payload}, ensure_ascii=False))


def main() -> None:
    executor = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"calculate"})),
                            events=ConsoleEvents())
    executor.register(CALCULATOR_SPEC, calculate)
    context = ExecutionContext(user_id="demo", session_id="demo-session", run_id="demo-run")
    print("离线工具演示：以下调用项由程序构造，不会访问模型或配置文件。")
    print("工具说明:", json.dumps([to_responses_tool(s) for s in executor.list_specs()], ensure_ascii=False, indent=2))
    cases = [
        ("正常调用", "calculate", '{"operation":"add","a":12,"b":8}'),
        ("参数类型错误", "calculate", '{"operation":"add","a":"12","b":8}'),
        ("业务失败", "calculate", '{"operation":"divide","a":12,"b":0}'),
        ("未知工具", "unknown", '{}'),
    ]
    for index, (label, name, arguments) in enumerate(cases, 1):
        item = {"type": "function_call", "call_id": f"demo-{index}", "name": name,
                "arguments": arguments}
        print(f"\n{label}，输入:", json.dumps(item, ensure_ascii=False))
        result = executor.execute(from_responses_call(item), context)
        print("交回模型的输出:", json.dumps(to_responses_output(result), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

"""离线演示：用模拟的工具调用项展示整个执行链，不调用模型。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..core.models import AgentEvent, ExecutionContext
from .adapters import from_responses_call, to_responses_output, to_responses_tool
from .factory import create_readonly_executor, create_tool_registry


class ConsoleEvents:
    def emit(self, event: AgentEvent) -> None:
        print("事件:", json.dumps({"name": event.name, **event.payload}, ensure_ascii=False))


def _run_demo(workspace: Path) -> None:
    registry = create_tool_registry(workspace)
    executor = create_readonly_executor(registry, events=ConsoleEvents())
    context = ExecutionContext(user_id="demo", session_id="demo-session", run_id="demo-run")
    print("离线工具演示：以下调用项由程序构造，不会访问模型或配置文件。")
    print("工具说明:", json.dumps([to_responses_tool(s) for s in executor.list_specs()], ensure_ascii=False, indent=2))
    cases = [
        ("正常调用", "calculate", '{"operation":"add","a":12,"b":8}'),
        ("参数类型错误", "calculate", '{"operation":"add","a":"12","b":8}'),
        ("业务失败", "calculate", '{"operation":"divide","a":12,"b":0}'),
        ("未知工具", "unknown", '{}'),
        ("读取文件", "read", '{"path":"note.txt"}'),
        ("拒绝未授权写入", "write", '{"path":"new.txt","content":"hello"}'),
        ("拒绝未授权命令", "shell", '{"command":"pwd"}'),
        ("搜索尚未配置", "web_search", '{"query":"Agent 工具调用"}'),
    ]
    for index, (label, name, arguments) in enumerate(cases, 1):
        item = {"type": "function_call", "call_id": f"demo-{index}", "name": name,
                "arguments": arguments}
        print(f"\n{label}，输入:", json.dumps(item, ensure_ascii=False))
        result = executor.execute(from_responses_call(item), context)
        print("交回模型的输出:", json.dumps(to_responses_output(result), ensure_ascii=False, indent=2))


def main() -> None:
    with TemporaryDirectory(prefix="agent-tools-demo-") as directory:
        workspace = Path(directory)
        (workspace / "note.txt").write_text("这是离线演示文件。", encoding="utf-8")
        _run_demo(workspace)


if __name__ == "__main__":
    main()

"""手写 Responses API 工具循环。运行：python3 toolloop/main.py。"""

import json
import math
import operator
from pathlib import Path

from openai import OpenAI


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"
MAX_ROUNDS = 10
INSTRUCTIONS = (
    "你是一个演示工具调用的助手。所有算术计算都必须调用 calculate 工具。"
    "需要依赖上一步结果时，先等待工具结果，再发起下一次调用。"
    "工具失败时可以修正参数重试；得到结果后，用中文回答用户。"
)
TOOLS = [
    {
        "type": "function",
        "name": "calculate",
        "description": "对两个数做一次加、减、乘或除运算，返回计算结果。",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["add", "subtract", "multiply", "divide"],
                    "description": "要执行的运算。",
                },
                "a": {"type": "number", "description": "第一个数（除法的被除数）。"},
                "b": {"type": "number", "description": "第二个数（除法的除数）。"},
            },
            "required": ["operation", "a", "b"],
            "additionalProperties": False,
        },
        "strict": True,
    }
]


def show(label, value):
    print(f"\n{'=' * 20} {label} {'=' * 20}")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def execute_tool(name, arguments):
    """实际执行发生在本地程序中；模型只提供工具名和 JSON 参数。"""
    try:
        if name != "calculate":
            raise ValueError(f"未知工具：{name}")
        args = json.loads(arguments)
        if not isinstance(args, dict) or set(args) != {"operation", "a", "b"}:
            raise ValueError("参数必须包含且仅包含 operation、a、b")
        operations = {
            "add": operator.add,
            "subtract": operator.sub,
            "multiply": operator.mul,
            "divide": operator.truediv,
        }
        if not isinstance(args["operation"], str) or args["operation"] not in operations:
            raise ValueError("不支持的运算")
        a, b = args["a"], args["b"]
        if any(type(n) not in (int, float) or not math.isfinite(n) for n in (a, b)):
            raise ValueError("a 和 b 必须是有限的数字")
        result = operations[args["operation"]](a, b)
        if not math.isfinite(result):
            raise ValueError("计算结果超出有限数字范围")
        return {"result": result}
    except (ValueError, TypeError, ZeroDivisionError, OverflowError) as error:
        # 失败也是工具结果，交回模型，让它有机会修正参数。
        return {"error": str(error)}


def run_agent(client, model, prompt):
    # 自己维护上下文，每轮发送完整历史，不依赖服务端保存上一轮响应。
    history = [{"role": "user", "content": prompt}]

    for round_number in range(1, MAX_ROUNDS + 1):
        # 1. 给模型工具说明和当前上下文。
        request = {
            "model": model,
            "instructions": INSTRUCTIONS,
            "tools": TOOLS,
            "input": history,
            "store": False,
        }
        show(f"第 {round_number} 轮 → 模型请求", request)
        response = client.responses.create(**request)
        show(f"第 {round_number} 轮 ← 模型响应", response.model_dump(mode="json"))
        if response.status != "completed":
            raise RuntimeError(f"模型响应未完成，停止循环：{response.status}")

        # 2. 保留模型的全部输出，包括 function_call、文本和 reasoning 等项。
        #    function_call_output 必须与对应的 function_call 一起出现在历史中。
        history.extend(item.model_dump(mode="json") for item in response.output)
        calls = [item for item in response.output if item.type == "function_call"]
        if not calls:
            print(f"\n最终回答：{response.output_text}")
            return response.output_text

        # 3. 执行本轮所有工具调用，使用 call_id 将结果关联到对应调用。
        for call in calls:
            show("程序执行工具", {"name": call.name, "arguments": call.arguments})
            result = execute_tool(call.name, call.arguments)
            tool_output = {
                "type": "function_call_output",
                "call_id": call.call_id,
                "output": json.dumps(result, ensure_ascii=False),
            }
            show("工具结果 → 加入下一轮请求", tool_output)
            history.append(tool_output)

        # 4. 进入下一轮，让模型根据工具结果继续调用或给出最终回答。

    raise RuntimeError(f"达到 {MAX_ROUNDS} 轮上限，停止循环；尚未获得最终回答。")


def main():
    with CONFIG_PATH.open(encoding="utf-8") as config_file:
        config = json.load(config_file)
    for field in ("model", "base_url", "key"):
        if not config.get(field):
            raise ValueError(f"根目录 config.json 缺少配置项：{field}")

    prompt = input("请输入任务（回车使用示例）：").strip()
    prompt = prompt or "先计算 12 加 8，再把上一步的结果乘以 3，告诉我最终结果。"
    with OpenAI(api_key=config["key"], base_url=config["base_url"]) as client:
        run_agent(client, config["model"], prompt)


if __name__ == "__main__":
    main()

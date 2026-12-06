"""Responses API 使用平铺的函数定义，通过 call_id 关联执行结果。"""

import json
from copy import deepcopy
from dataclasses import asdict
from typing import Any

from .models import ToolCall, ToolResult, ToolSpec


def to_responses_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "name": spec.name,
        "description": spec.description,
        "parameters": deepcopy(spec.parameters),
        # 通用工具允许可选参数，暂不强制服务端 strict 子集；本地仍严格校验。
        "strict": False,
    }


def from_responses_call(item: dict[str, Any]) -> ToolCall:
    if item.get("type") != "function_call":
        raise ValueError("输入项必须是 Responses function_call")
    for field in ("call_id", "name", "arguments"):
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise ValueError(f"工具调用缺少有效字符串字段：{field}")
    return ToolCall(call_id=item["call_id"], name=item["name"], arguments=item["arguments"])


def to_responses_output(result: ToolResult) -> dict[str, str]:
    payload: dict[str, Any] = {"success": result.success}
    if result.success:
        payload["data"] = result.data
        if result.sources:
            payload["sources"] = [asdict(source) for source in result.sources]
    else:
        payload["error"] = {"code": result.error_code, "message": result.error,
                            "retryable": result.retryable}
    return {"type": "function_call_output", "call_id": result.call_id,
            "output": json.dumps(payload, ensure_ascii=False, allow_nan=False)}

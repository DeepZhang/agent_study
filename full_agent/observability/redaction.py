"""事件的 JSON 转换与凭据、推理字段过滤。"""

from dataclasses import asdict, fields
import math
from typing import Any

from ..core.models import AgentEvent


_SENSITIVE_KEYS = {
    "key", "api_key", "apikey", "secret", "password", "passwd",
    "authorization", "access_token", "refresh_token", "cookie",
}


def _safe_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return normalized in _SENSITIVE_KEYS or normalized.endswith(("_key", "_secret", "_token"))


def redact(value: Any, *, max_string_bytes: int = 4096) -> Any:
    """复制并过滤常见凭据、非公开推理字段；长文本会截断。"""
    if isinstance(value, dict):
        if str(value.get("type", "")).lower() == "reasoning":
            return {"type": "reasoning", "content": "[OMITTED]"}
        return {
            str(key): "[REDACTED]" if _safe_key(str(key)) else redact(item, max_string_bytes=max_string_bytes)
            for key, item in value.items()
            if str(key).lower().replace("-", "_") not in {"reasoning", "chain_of_thought", "chainofthought", "cot"}
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, max_string_bytes=max_string_bytes) for item in value]
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        if len(encoded) <= max_string_bytes:
            return value
        return encoded[:max_string_bytes].decode("utf-8", errors="ignore") + "…[truncated]"
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def event_dict(event: AgentEvent) -> dict[str, Any]:
    """将事件转换为脱敏的 JSON 可序列化字典。"""
    data = asdict(event)
    data["payload"] = redact(data["payload"])
    return data


def event_from_dict(data: dict[str, Any]) -> AgentEvent:
    """读取 JSONL 中的事件；忽略未来版本增加的字段。"""
    names = {item.name for item in fields(AgentEvent)}
    values = {name: data[name] for name in names if name in data}
    values.setdefault("payload", {})
    return AgentEvent(**values)

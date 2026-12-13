"""线程安全的事件存储、查询和多后端扇出。"""

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import threading
from typing import Iterable

from ..core.models import AgentEvent
from .redaction import event_from_dict, redact
from .service import EventQuery, EventSink


_CONTENT_KEYS = {"request", "response", "instructions", "input", "output", "arguments",
                 "data", "result", "content", "text", "error", "goal", "acceptance_checks",
                 "change_reason", "reason"}


def _stored_event(event: AgentEvent, *, capture_payload: bool, max_string_bytes: int = 4096) -> AgentEvent:
    data = asdict(event)
    payload = redact(event.payload, max_string_bytes=max_string_bytes)
    if not capture_payload:
        omitted = sorted(_CONTENT_KEYS & payload.keys())
        payload = {key: value for key, value in payload.items() if key not in _CONTENT_KEYS}
        if omitted:
            payload["content_fields_omitted"] = omitted
    data["payload"] = payload
    return AgentEvent(**data)


def _encode_bounded_event(event: AgentEvent, *, max_event_bytes: int,
                          original_payload: dict) -> str:
    data = asdict(event)
    line = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(line.encode("utf-8")) > max_event_bytes:
        data["payload"] = {"content_fields_omitted": ["event_payload_too_large"],
                           "original_payload_keys": sorted(map(str, original_payload.keys()))[:64]}
        line = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(line.encode("utf-8")) > max_event_bytes:
            raise ValueError("事件元数据超过 max_event_bytes")
    return line


def _matches(event: AgentEvent, *, event_id: str | None, run_id: str | None,
             session_id: str | None, span_id: str | None, call_id: str | None,
             tool_id: str | None, tool_name: str | None, name: str | None) -> bool:
    requested_call_id = call_id if call_id is not None else tool_id
    payload_call_id = event.payload.get("call_id")
    model_call_ids = event.payload.get("tool_call_ids")
    call_matches = requested_call_id is None or payload_call_id == requested_call_id or (
        isinstance(model_call_ids, list) and requested_call_id in model_call_ids
    )
    return (
        (event_id is None or event.event_id == event_id)
        and (run_id is None or event.run_id == run_id)
        and (session_id is None or event.session_id == session_id)
        and (span_id is None or event.span_id == span_id)
        and call_matches
        and (tool_name is None or event.payload.get("tool_name", event.payload.get("tool")) == tool_name)
        and (name is None or event.name == name)
    )


class InMemoryEventStore:
    """适合测试和短期调试的线程安全事件存储。"""

    def __init__(self, *, max_events: int = 10000, capture_payload: bool = False,
                 max_string_bytes: int = 4096, max_event_bytes: int = 262144):
        if (type(max_events) is not int or max_events <= 0 or type(capture_payload) is not bool
                or type(max_string_bytes) is not int or max_string_bytes <= 0
                or type(max_event_bytes) is not int or max_event_bytes <= 0):
            raise ValueError("事件数量和大小限制必须为正整数，capture_payload 必须是布尔值")
        self.max_events = max_events
        self.capture_payload = capture_payload
        self.max_string_bytes, self.max_event_bytes = max_string_bytes, max_event_bytes
        self._events: list[AgentEvent] = []
        self._lock = threading.RLock()

    def emit(self, event: AgentEvent) -> None:
        if not isinstance(event, AgentEvent):
            raise TypeError("只能记录 AgentEvent")
        stored = _stored_event(event, capture_payload=self.capture_payload,
                               max_string_bytes=self.max_string_bytes)
        encoded = _encode_bounded_event(stored, max_event_bytes=self.max_event_bytes,
                                       original_payload=event.payload)
        stored = event_from_dict(json.loads(encoded))
        with self._lock:
            self._events.append(stored)
            if len(self._events) > self.max_events:
                del self._events[:len(self._events) - self.max_events]

    def query(self, *, event_id: str | None = None, run_id: str | None = None,
              session_id: str | None = None, span_id: str | None = None,
              call_id: str | None = None, tool_id: str | None = None,
              tool_name: str | None = None, name: str | None = None) -> list[AgentEvent]:
        with self._lock:
            return [deepcopy(event) for event in self._events
                    if _matches(event, event_id=event_id, run_id=run_id, session_id=session_id,
                                span_id=span_id, call_id=call_id, tool_id=tool_id,
                                tool_name=tool_name, name=name)]

    def all(self) -> list[AgentEvent]:
        return self.query()


class JsonlEventStore:
    """追加写 JSONL 事件存储，进程重启后仍可按关联字段查询。"""

    def __init__(self, path: str | Path, *, max_string_bytes: int = 4096,
                 capture_payload: bool = False, max_event_bytes: int = 262144):
        if not str(path).strip():
            raise ValueError("事件文件路径不能为空")
        self.path = Path(path)
        if type(max_string_bytes) is not int or max_string_bytes <= 0:
            raise ValueError("max_string_bytes 必须是正整数")
        if type(max_event_bytes) is not int or max_event_bytes <= 0:
            raise ValueError("max_event_bytes 必须为正整数")
        if type(capture_payload) is not bool:
            raise ValueError("capture_payload 必须是布尔值")
        self.max_string_bytes = max_string_bytes
        self.max_event_bytes = max_event_bytes
        self.capture_payload = capture_payload
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: AgentEvent) -> None:
        if not isinstance(event, AgentEvent):
            raise TypeError("只能记录 AgentEvent")
        stored = _stored_event(event, capture_payload=self.capture_payload,
                               max_string_bytes=self.max_string_bytes)
        line = _encode_bounded_event(stored, max_event_bytes=self.max_event_bytes,
                                     original_payload=event.payload)
        with self._lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    def query(self, *, event_id: str | None = None, run_id: str | None = None,
              session_id: str | None = None, span_id: str | None = None,
              call_id: str | None = None, tool_id: str | None = None,
              tool_name: str | None = None, name: str | None = None) -> list[AgentEvent]:
        if not self.path.exists():
            return []
        result: list[AgentEvent] = []
        with self._lock, self.path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    event = event_from_dict(json.loads(line))
                except (json.JSONDecodeError, TypeError, ValueError) as error:
                    raise ValueError(f"事件文件第 {line_number} 行无效") from error
                if _matches(event, event_id=event_id, run_id=run_id, session_id=session_id,
                             span_id=span_id, call_id=call_id, tool_id=tool_id,
                             tool_name=tool_name, name=name):
                    result.append(event)
        return result


class FanoutEventSink:
    """把事件写到多个后端；单个后端失败不会阻止其他后端。"""

    def __init__(self, sinks: Iterable[EventSink]):
        self.sinks = tuple(sinks)

    def emit(self, event: AgentEvent) -> None:
        errors = []
        for sink in self.sinks:
            try:
                sink.emit(event)
            except Exception as error:  # 后端故障不能重放 Agent 动作
                errors.append(error)
        if errors:
            raise RuntimeError(f"{len(errors)} 个事件后端写入失败") from errors[0]

"""离线演示：写入 JSONL 事件并按 run/span 查询。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from . import JsonlEventStore, new_span_id
from ..core.models import AgentEvent


def main() -> None:
    run_id = "demo-run"
    span_id = new_span_id()
    with TemporaryDirectory(prefix="agent-observability-") as directory:
        path = Path(directory) / "events.jsonl"
        writer = JsonlEventStore(path)
        writer.emit(AgentEvent(run_id, "model.started", {"model": "demo-model"}, span_id=span_id))
        writer.emit(AgentEvent(run_id, "model.completed", {
            "model": "demo-model", "success": True, "usage": {"input_tokens": 32},
        }, span_id=span_id))
        # 新建 reader，演示 JSONL 文件可供后续进程重新查询。
        events = JsonlEventStore(path).query(run_id=run_id, span_id=span_id)
        print(json.dumps([{
            "event_id": event.event_id,
            "event": event.name,
            "span_id": event.span_id,
            "payload": event.payload,
        } for event in events], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

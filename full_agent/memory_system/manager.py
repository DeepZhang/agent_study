"""记忆业务入口；触发时机由 Runtime/调用方决定，不自行启动 Agent 循环。"""

from dataclasses import asdict
import sqlite3
from uuid import uuid4

from ..core.models import SourceRef
from .errors import MemoryConflict
from .models import IndexReport, MemoryRecord, WorkingMemory
from .sqlite_store import json_text


def identifier(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\0" in value:
        raise ValueError("标识符必须是长度 1～256 的非空字符串")


def bounded_json(value, limit=1048576):
    if len(json_text(value).encode("utf-8")) > limit:
        raise ValueError("记忆记录超过大小限制")


class MemoryManager:
    def __init__(self, store, retriever, index_name: str, indexer=None, index=None):
        self.store, self.retriever, self.index_name = store, retriever, index_name
        self.indexer, self.index = indexer, index

    def open_session(self, user_id: str, session_id: str) -> None:
        identifier(user_id)
        identifier(session_id)
        self.store.open_session(user_id, session_id)

    def start_run(self, user_id: str, session_id: str, run_id: str) -> None:
        for value in (user_id, session_id, run_id):
            identifier(value)
        self.store.start_run(user_id, session_id, run_id)

    def append_message(self, user_id: str, session_id: str, message: dict, *,
                       message_id: str | None = None, run_id: str | None = None):
        if not isinstance(message, dict):
            raise ValueError("会话交互项必须是字典")
        message_id = message_id if message_id is not None else str(uuid4())
        for value in (user_id, session_id, message_id):
            identifier(value)
        if run_id is not None:
            identifier(run_id)
        bounded_json(message)
        return self.store.append_message(user_id, session_id, message, message_id=message_id, run_id=run_id)

    def get_conversation(self, user_id: str, session_id: str, *, after_sequence: int = 0, limit: int = 100):
        identifier(user_id)
        identifier(session_id)
        if type(after_sequence) is not int or after_sequence < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("会话分页参数无效")
        return self.store.get_conversation(user_id, session_id, after_sequence, limit)

    def read_working(self, user_id: str, run_id: str) -> WorkingMemory:
        identifier(user_id)
        identifier(run_id)
        return self.store.read_working(user_id, run_id)

    def save_working(self, user_id: str, memory: WorkingMemory) -> WorkingMemory:
        identifier(user_id)
        identifier(memory.run_id)
        if (not isinstance(memory.facts, dict) or not isinstance(memory.open_questions, list)
                or not all(isinstance(q, str) for q in memory.open_questions)
                or not all(isinstance(s, SourceRef) for s in memory.sources)
                or type(memory.revision) is not int or memory.revision < 0):
            raise ValueError("工作记忆结构或版本无效")
        bounded_json(asdict(memory))
        return self.store.save_working(user_id, memory)

    def remember(self, record: MemoryRecord, *, expected_version_id: str | None = None) -> MemoryRecord:
        for value in (record.user_id, record.memory_id, record.kind):
            identifier(value)
        if (not isinstance(record.content, str) or not record.content.strip()
                or len(record.content) > 2000 or not isinstance(record.source, SourceRef) or not record.active):
            raise ValueError("长期记忆需提供有效原文和来源；原文最多 2000 字符，遗忘请使用 forget")
        identifier(record.source.source_id)
        identifier(record.source.kind)
        if record.fact_key is not None:
            identifier(record.fact_key)
        if expected_version_id is not None:
            identifier(expected_version_id)
        bounded_json(asdict(record), 32768)
        try:
            return self.store.remember(record, self.index_name, expected_version_id)
        except sqlite3.IntegrityError as error:
            raise MemoryConflict("记忆约束冲突，未保存；请检查已有事实或重新读取当前版本") from error

    def get(self, user_id: str, memory_id: str) -> MemoryRecord:
        identifier(user_id)
        identifier(memory_id)
        return self.store.get(user_id, memory_id)

    def forget(self, user_id: str, memory_id: str) -> None:
        identifier(user_id)
        identifier(memory_id)
        self.store.forget(user_id, memory_id, self.index_name)

    def recall_details(self, user_id: str, query: str, limit: int = 5, *, kind=None, fact_key=None):
        identifier(user_id)
        if not isinstance(query, str) or len(query) > 2000 or (not query.strip() and fact_key is None):
            raise ValueError("召回需提供查询文本或精确事实标识")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("召回数量必须在 1～100 之间")
        for value in (kind, fact_key):
            if value is not None:
                identifier(value)
        return self.retriever.recall(user_id, query, limit, kind=kind, fact_key=fact_key)

    def recall(self, user_id: str, query: str, limit: int = 5, *, kind=None, fact_key=None):
        return self.recall_details(user_id, query, limit, kind=kind, fact_key=fact_key).records

    def process_index_jobs(self, limit: int = 20) -> IndexReport:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("索引任务批次必须在 1～1000 之间")
        if self.indexer is None:
            return IndexReport(pending=self.store.pending_jobs())
        return self.indexer.process(limit)

    def reindex(self, user_id: str) -> int:
        identifier(user_id)
        return self.store.reindex(user_id, self.index_name)

    def close(self) -> None:
        try:
            if self.index is not None:
                self.index.close()
        finally:
            self.store.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from ..core.models import SourceRef


@dataclass(frozen=True)
class MemoryRecord:
    user_id: str
    content: str
    kind: str
    source: SourceRef
    memory_id: str = field(default_factory=lambda: str(uuid4()))
    fact_key: str | None = None
    value: Any = None
    version_id: str | None = None
    version: int = 0
    created_at: str = ""
    updated_at: str = ""
    active: bool = True


@dataclass
class WorkingMemory:
    run_id: str
    facts: dict[str, Any] = field(default_factory=dict)
    open_questions: list[str] = field(default_factory=list)
    sources: list[SourceRef] = field(default_factory=list)
    revision: int = 0


@dataclass(frozen=True)
class ConversationMessage:
    message_id: str
    session_id: str
    run_id: str | None
    sequence: int
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class RecallResult:
    records: list[MemoryRecord]
    mode: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class IndexReport:
    completed: int = 0
    failed: int = 0
    pending: int = 0

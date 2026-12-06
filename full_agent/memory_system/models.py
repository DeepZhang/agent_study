from dataclasses import dataclass, field
from typing import Any

from ..core.models import SourceRef


@dataclass
class MemoryRecord:
    memory_id: str
    user_id: str
    content: str
    kind: str
    source: SourceRef
    created_at: str
    updated_at: str
    active: bool = True


@dataclass
class WorkingMemory:
    run_id: str
    facts: dict[str, Any] = field(default_factory=dict)
    open_questions: list[str] = field(default_factory=list)
    sources: list[SourceRef] = field(default_factory=list)

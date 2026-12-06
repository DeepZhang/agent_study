from dataclasses import dataclass, field

from ..core.models import SourceRef


@dataclass
class Evidence:
    chunk_id: str
    content: str
    source: SourceRef
    score: float


@dataclass
class IngestReport:
    document_id: str
    chunk_count: int
    updated: bool


@dataclass
class EvidenceAssessment:
    sufficient: bool
    gaps: list[str] = field(default_factory=list)
    suggested_queries: list[str] = field(default_factory=list)

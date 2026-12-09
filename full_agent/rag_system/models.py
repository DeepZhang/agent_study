from dataclasses import dataclass, field

from ..core.models import SourceRef


@dataclass
class Evidence:
    chunk_id: str
    content: str
    source: SourceRef
    score: float
    document_id: str = ""
    version_id: str = ""
    title: str = ""
    section: str = ""
    ordinal: int = 0
    methods: tuple[str, ...] = ()
    trust_level: str = "external"


@dataclass
class IngestReport:
    document_id: str
    chunk_count: int
    updated: bool
    version_id: str = ""
    status: str = "published"


@dataclass(frozen=True)
class IndexReport:
    completed: int = 0
    failed: int = 0
    pending: int = 0


@dataclass
class SearchReport:
    evidence: list[Evidence]
    mode: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Block:
    content: str
    section: str
    location: str
    kind: str = "paragraph"


@dataclass(frozen=True)
class Chunk:
    content: str
    embedding_text: str
    section: str
    location: str
    ordinal: int


@dataclass
class EvidenceAssessment:
    sufficient: bool
    gaps: list[str] = field(default_factory=list)
    suggested_queries: list[str] = field(default_factory=list)

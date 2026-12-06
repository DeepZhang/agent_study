from dataclasses import dataclass, field
from typing import Any

from ..core.models import SourceRef


@dataclass
class ContextItem:
    item_id: str
    kind: str
    content: Any
    source: SourceRef
    priority: int = 5  # 数值越小越重要
    relevance: float = 1.0
    token_estimate: int = 0
    required: bool = False
    group_id: str | None = None  # 工具交互等不可任意拆分的单元
    trust_level: str = "external_data"


@dataclass(frozen=True)
class ContextBudget:
    window_tokens: int
    output_reserve: int
    safety_margin: int

    def __post_init__(self) -> None:
        if self.window_tokens <= 0 or self.output_reserve < 0 or self.safety_margin < 0:
            raise ValueError("上下文容量必须为正数，输出预留和安全余量不能为负数")
        if self.input_limit <= 0:
            raise ValueError("上下文容量必须大于输出预留与安全余量之和")

    @property
    def input_limit(self) -> int:
        return self.window_tokens - self.output_reserve - self.safety_margin


@dataclass
class ContextRequest:
    run_id: str
    model: str
    instructions: str
    budget: ContextBudget
    items: list[ContextItem] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ContextSnapshot:
    snapshot_id: str
    run_id: str
    request: dict[str, Any]  # 不含 API key 的实际 Responses API 请求体
    estimated_input_tokens: int
    selected_ids: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    compressed_ids: list[str] = field(default_factory=list)

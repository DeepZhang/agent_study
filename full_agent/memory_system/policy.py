"""自动记忆的召回与写入边界；模型输出本身不是可信长期事实。"""

from dataclasses import dataclass
import json
from typing import Callable, Iterable, Protocol

from ..context_system.models import ContextItem
from ..core.models import ExecutionContext, SourceRef
from ..planning_system.models import (
    PlanStep, StepResult, TaskSpec, VerificationReport, VerificationStatus,
)
from .errors import MemoryConflict
from .models import MemoryRecord
from .service import MemoryService


@dataclass(frozen=True)
class MemoryPolicy:
    recall_limit: int = 5
    min_relevance: float = 0.25
    max_query_chars: int = 2000

    def __post_init__(self) -> None:
        if type(self.recall_limit) is not int or not 1 <= self.recall_limit <= 20:
            raise ValueError("自动召回数量必须在 1～20 之间")
        if type(self.min_relevance) not in (int, float) or not 0 <= self.min_relevance <= 1:
            raise ValueError("自动召回相关度阈值必须在 0～1 之间")
        if type(self.max_query_chars) is not int or not 64 <= self.max_query_chars <= 2000:
            raise ValueError("自动召回查询长度必须在 64～2000 字符之间")


@dataclass(frozen=True)
class MemoryCandidate:
    """调用方明确提交的候选；Runtime 不会自行从模型文本中抽取。"""

    content: str
    kind: str
    fact_key: str | None = None
    value: object = None
    expected_version_id: str | None = None
    memory_id: str | None = None


@dataclass(frozen=True)
class PostStepMemoryReport:
    remembered: tuple[MemoryRecord, ...] = ()
    skipped: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()


class CandidateExtractor(Protocol):
    def __call__(
        self,
        context: ExecutionContext,
        task: TaskSpec,
        step: PlanStep,
        result: StepResult,
        verification: VerificationReport,
    ) -> Iterable[MemoryCandidate]: ...


class AutomaticMemory:
    """把 MemoryService 接到 Runtime：执行前召回，验证后处理明确候选。"""

    def __init__(
        self,
        memory: MemoryService,
        *,
        policy: MemoryPolicy | None = None,
        candidate_extractor: CandidateExtractor | None = None,
    ):
        self.memory = memory
        self.policy = policy or MemoryPolicy()
        self.candidate_extractor = candidate_extractor

    @staticmethod
    def _query(task: TaskSpec, step: PlanStep, feedback: VerificationReport | None) -> str:
        parts = [
            task.goal,
            *task.constraints,
            step.objective,
            step.expected_output,
            *((check.detail for check in feedback.checks
               if check.status != VerificationStatus.PASSED) if feedback else ()),
        ]
        return "\n".join(part for part in parts if part)

    def recall_for_execution(
        self,
        context: ExecutionContext,
        task: TaskSpec,
        step: PlanStep,
        *,
        feedback: VerificationReport | None = None,
    ) -> list[ContextItem]:
        query = self._query(task, step, feedback)[:self.policy.max_query_chars]
        if not query.strip():
            return []
        details = self.memory.recall_details(context.user_id, query, self.policy.recall_limit)
        selected, seen_content = [], set()
        for rank, record in enumerate(details.records, start=1):
            if not record.active or record.user_id != context.user_id:
                continue
            normalized = json.dumps([record.kind, record.content], ensure_ascii=False, sort_keys=True)
            if normalized in seen_content:
                continue
            relevance = 1 / rank
            if relevance < self.policy.min_relevance:
                continue
            selected.append(ContextItem(
                item_id=f"memory:{record.memory_id}:{record.version_id}",
                kind="memory",
                content={
                    "memory_id": record.memory_id,
                    "version_id": record.version_id,
                    "kind": record.kind,
                    "fact_key": record.fact_key,
                    "content": record.content,
                    "source": {
                        "source_id": record.source.source_id,
                        "kind": record.source.kind,
                        "location": record.source.location,
                    },
                },
                source=record.source,
                priority=6,
                relevance=relevance,
                trust_level="external_data",
                source_version=record.version_id,
            ))
            seen_content.add(normalized)
        return selected

    def context_provider(self, context, task, step):
        """兼容 ModelStepExecutor 的基础 provider 接口。"""
        return self.recall_for_execution(context, task, step)

    def after_verified_step(
        self,
        context: ExecutionContext,
        task: TaskSpec,
        step: PlanStep,
        result: StepResult,
        verification: VerificationReport,
    ) -> PostStepMemoryReport:
        if not verification.passed or self.candidate_extractor is None:
            return PostStepMemoryReport(skipped=("unverified_or_no_extractor",))
        candidates = list(self.candidate_extractor(context, task, step, result, verification))
        remembered, skipped, conflicts = [], [], []
        source = SourceRef(result.artifact_id, "verified_step_output")
        for candidate in candidates:
            if not isinstance(candidate, MemoryCandidate):
                skipped.append("invalid_candidate")
                continue
            record = MemoryRecord(
                user_id=context.user_id,
                content=candidate.content,
                kind=candidate.kind,
                source=source,
                fact_key=candidate.fact_key,
                value=candidate.value,
                **({"memory_id": candidate.memory_id} if candidate.memory_id else {}),
            )
            try:
                remembered.append(self.memory.remember(
                    record, expected_version_id=candidate.expected_version_id
                ))
            except MemoryConflict as error:
                conflicts.append(str(error))
            except (TypeError, ValueError):
                skipped.append("invalid_candidate")
        return PostStepMemoryReport(tuple(remembered), tuple(skipped), tuple(conflicts))

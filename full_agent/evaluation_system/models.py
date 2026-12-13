"""评估输入、结果和基线报告；不把一次运行分数解释成通用智能指标。"""

from dataclasses import asdict, dataclass
from typing import Any

from ..runtime.models import RunStatus


@dataclass(frozen=True)
class EvaluationExpectation:
    status: RunStatus
    stop_reason: str | None = None
    final_answer: str | None = None
    required_transitions: tuple[str, ...] = ()
    min_model_calls: int = 0
    max_model_calls: int | None = None
    min_tool_calls: int = 0
    max_tool_calls: int | None = None
    min_fixes: int = 0
    min_replans: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.status, RunStatus):
            raise ValueError("评估期望状态必须是 RunStatus")
        for name in ("min_model_calls", "min_tool_calls", "min_fixes", "min_replans"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError("评估最小计数必须是非负整数")
        for name in ("max_model_calls", "max_tool_calls"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("评估最大计数必须是非负整数")
        if self.max_model_calls is not None and self.max_model_calls < self.min_model_calls:
            raise ValueError("模型调用上下限无效")
        if self.max_tool_calls is not None and self.max_tool_calls < self.min_tool_calls:
            raise ValueError("工具调用上下限无效")


@dataclass(frozen=True)
class EvaluationCase:
    case_id: str
    goal: str
    acceptance_checks: tuple[str, ...]
    expectation: EvaluationExpectation
    constraints: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("case_id", "goal"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("评估场景标识和目标不能为空")
        if isinstance(self.acceptance_checks, str) or not self.acceptance_checks:
            raise ValueError("评估场景必须包含验收规则")
        if any(not isinstance(value, str) or not value.strip() for value in self.acceptance_checks):
            raise ValueError("评估验收规则不能为空")


@dataclass(frozen=True)
class EvaluationMetrics:
    model_calls: int = 0
    tool_calls: int = 0
    fixes: int = 0
    replans: int = 0
    duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class EvaluationResult:
    case_id: str
    passed: bool
    status: str
    stop_reason: str | None
    final_answer: str | None
    metrics: EvaluationMetrics
    failures: tuple[str, ...] = ()
    error_type: str | None = None

    def as_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["metrics"] = asdict(self.metrics)
        return value


@dataclass(frozen=True)
class EvaluationSuite:
    suite_id: str
    cases: tuple[EvaluationCase, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.suite_id, str) or not self.suite_id.strip() or not self.cases:
            raise ValueError("评估套件必须有标识和至少一个场景")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("评估套件中的场景 ID 不能重复")


@dataclass(frozen=True)
class SuiteResult:
    suite_id: str
    results: tuple[EvaluationResult, ...]
    pass_rate: float

    @classmethod
    def from_results(cls, suite_id: str, results):
        values = tuple(results)
        passed = sum(result.passed for result in values)
        return cls(suite_id, values, passed / len(values) if values else 0.0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "pass_rate": self.pass_rate,
            "results": [result.as_dict() for result in self.results],
        }


@dataclass(frozen=True)
class Regression:
    case_id: str
    kind: str
    detail: str


@dataclass(frozen=True)
class RegressionReport:
    regressions: tuple[Regression, ...] = ()
    new_passes: tuple[str, ...] = ()
    missing_cases: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.regressions and not self.missing_cases

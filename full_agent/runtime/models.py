from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4

from ..core.models import ExecutionContext, SourceRef
from ..planning_system.models import ExecutedTool, Plan, StepResult, TaskSpec, VerificationReport


class RunStatus(str, Enum):
    CREATED = "created"
    PLANNING = "planning"
    REPLANNING = "replanning"
    RUNNING = "running"
    VERIFYING = "verifying"
    FIXING = "fixing"
    WAITING_USER = "waiting_user"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class RunLimits:
    max_rounds: int = 20
    max_replans: int = 2
    max_tool_calls: int = 30
    max_model_calls: int = 40
    max_fixes: int = 4
    max_same_failure: int = 3
    max_seconds: float = 300

    def __post_init__(self) -> None:
        for name in ("max_rounds", "max_replans", "max_tool_calls", "max_model_calls", "max_fixes", "max_same_failure"):
            value = getattr(self, name)
            if type(value) is not int or value < (1 if name in ("max_rounds", "max_same_failure") else 0):
                raise ValueError("执行次数限制必须是有效的非负整数，轮数与重复失败上限至少为 1")
        import math
        if type(self.max_seconds) not in (int, float) or not math.isfinite(self.max_seconds) or self.max_seconds <= 0:
            raise ValueError("执行时间限制必须为有限正数")


@dataclass
class StepAttempt:
    step_id: str
    plan_revision: int
    phase: str
    result: StepResult
    verification: VerificationReport | None = None
    attempt_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass
class AgentState:
    context: ExecutionContext
    task: TaskSpec
    status: RunStatus = RunStatus.CREATED
    plan: Plan | None = None
    plan_history: list[Plan] = field(default_factory=list)
    results: dict[str, StepResult] = field(default_factory=dict)
    attempts: list[StepAttempt] = field(default_factory=list)
    task_reports: list[VerificationReport] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[SourceRef] = field(default_factory=list)
    round_count: int = 0
    replan_count: int = 0
    tool_call_count: int = 0
    model_call_count: int = 0
    fix_count: int = 0
    executed_calls: dict[str, ExecutedTool] = field(default_factory=dict)
    transitions: list[str] = field(default_factory=list)
    final_answer: str | None = None
    stop_reason: str | None = None
    fixes: set[str] = field(default_factory=set)
    feedbacks: dict[str, VerificationReport] = field(default_factory=dict)
    failure_counts: dict[str, int] = field(default_factory=dict)
    skill_bindings: dict[str, dict[str, Any]] = field(default_factory=dict)
    in_flight_tool: dict[str, Any] | None = None
    cancel_requested: bool = False
    cancel_reason: str = ""

    @property
    def goal(self) -> str:
        return self.task.goal

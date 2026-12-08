from dataclasses import dataclass, field
from enum import Enum
from uuid import uuid4

from ..core.models import SourceRef
from ..tool_system.models import ToolResult


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_VERIFICATION = "awaiting_verification"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class TaskSpec:
    """可信入口确定的任务契约，模型不能通过重规划修改它。"""

    goal: str
    acceptance_checks: tuple[str, ...]
    constraints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (not isinstance(self.goal, str) or not self.goal.strip()
                or isinstance(self.acceptance_checks, str) or isinstance(self.constraints, str)):
            raise ValueError("任务必须提供目标、验收规则集合和约束集合")
        object.__setattr__(self, "acceptance_checks", tuple(self.acceptance_checks))
        object.__setattr__(self, "constraints", tuple(self.constraints))
        for values in (self.acceptance_checks, self.constraints):
            if any(not isinstance(v, str) or not v.strip() for v in values) or len(set(values)) != len(values):
                raise ValueError("任务规则与约束必须是非空且不重复的字符串")
        if not self.acceptance_checks:
            raise ValueError("任务必须有至少一项独立的整体验收规则")


@dataclass
class PlanStep:
    step_id: str
    objective: str
    completion_criteria: list[str]  # 已注册的步骤验收规则 ID，描述从验证器获取
    depends_on: list[str] = field(default_factory=list)
    status: StepStatus = StepStatus.PENDING
    results: list[SourceRef] = field(default_factory=list)
    expected_output: str = ""
    required_tools: list[str] = field(default_factory=list)


@dataclass
class Plan:
    goal: str
    constraints: list[str] = field(default_factory=list)
    steps: list[PlanStep] = field(default_factory=list)
    revision: int = 1
    change_reason: str = "initial_plan"


class VerificationStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    UNVERIFIABLE = "unverifiable"


class StepAction(str, Enum):
    VERIFY = "verify"
    REPLAN = "replan"
    WAITING_USER = "waiting_user"


@dataclass
class ExecutedTool:
    name: str
    arguments: str
    result: ToolResult


@dataclass
class StepResult:
    """执行产物只是待验收候选；工具结果由执行器收集，不能来自模型声明。"""

    content: str
    action: StepAction = StepAction.VERIFY
    reason: str = ""
    invalidated_step_ids: list[str] = field(default_factory=list)
    evidence: list[SourceRef] = field(default_factory=list)
    tool_results: list[ExecutedTool] = field(default_factory=list)
    artifact_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass(frozen=True)
class CheckDefinition:
    check_id: str
    description: str
    scope: str = "step"  # step / task / both


@dataclass
class CheckResult:
    check_id: str
    status: VerificationStatus
    detail: str
    evidence: list[SourceRef] = field(default_factory=list)
    affected_step_ids: list[str] = field(default_factory=list)


@dataclass
class VerificationReport:
    scope: str
    plan_revision: int
    checks: list[CheckResult]
    step_id: str | None = None
    result_ids: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.status == VerificationStatus.PASSED for c in self.checks)

    @property
    def unverifiable(self) -> bool:
        return any(c.status == VerificationStatus.UNVERIFIABLE for c in self.checks)

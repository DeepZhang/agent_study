from dataclasses import dataclass, field
from enum import Enum

from ..core.models import SourceRef


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class PlanStep:
    step_id: str
    objective: str
    completion_criteria: list[str]
    depends_on: list[str] = field(default_factory=list)
    status: StepStatus = StepStatus.PENDING
    results: list[SourceRef] = field(default_factory=list)


@dataclass
class Plan:
    goal: str
    constraints: list[str] = field(default_factory=list)
    steps: list[PlanStep] = field(default_factory=list)
    revision: int = 1


@dataclass
class Assessment:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    needs_replan: bool = False
    needs_user_input: bool = False

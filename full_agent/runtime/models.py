from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..core.models import ExecutionContext, SourceRef
from ..planning_system.models import Plan


class RunStatus(str, Enum):
    CREATED = "created"
    PLANNING = "planning"
    RUNNING = "running"
    VERIFYING = "verifying"
    WAITING_USER = "waiting_user"
    COMPLETED = "completed"
    FAILED = "failed"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class RunLimits:
    max_rounds: int = 10
    max_replans: int = 2
    max_tool_calls: int = 20


@dataclass
class AgentState:
    context: ExecutionContext
    goal: str
    status: RunStatus = RunStatus.CREATED
    plan: Plan | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[SourceRef] = field(default_factory=list)
    round_count: int = 0
    replan_count: int = 0
    tool_call_count: int = 0
    final_answer: str | None = None
    stop_reason: str | None = None

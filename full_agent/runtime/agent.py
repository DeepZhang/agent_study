from dataclasses import dataclass
from typing import Protocol

from ..context_system.service import ContextService
from ..llm.client import ModelClient
from ..memory_system.service import MemoryService
from ..observability.service import EventSink
from ..planning_system.service import PlanningService
from ..rag_system.service import RagService
from ..tool_system.service import ToolService
from .models import AgentState, RunLimits


class CheckpointStore(Protocol):
    def save(self, state: AgentState) -> None: ...

    def load(self, run_id: str) -> AgentState: ...


@dataclass
class AgentServices:
    """由入口注入具体实现，Runtime 不创建数据库或各系统单例。"""

    model: ModelClient
    tools: ToolService
    memory: MemoryService
    planning: PlanningService
    rag: RagService
    context: ContextService
    checkpoints: CheckpointStore
    events: EventSink


class Agent:
    def __init__(self, services: AgentServices, limits: RunLimits | None = None):
        self.services = services
        self.limits = limits or RunLimits()

    def run(self, state: AgentState) -> AgentState:
        """后续按以下顺序实现唯一的任务控制循环。

        1. 加载或恢复状态，召回相关记忆。
        2. 创建或恢复计划。
        3. 构建上下文快照并请求模型。
        4. 处理本轮全部工具调用，或识别候选最终回答。
        5. 更新工作记忆、计划进度、计数和检查点。
        6. 依据证据验证结果，决定继续、重规划、等待或结束。

        达到限制必须返回 exhausted，不能伪装成正常完成。
        RAG 通过工具适配层调用，独立检索系统不控制外层循环。
        """
        raise NotImplementedError("执行循环尚未实现；当前仅建立模块边界与数据契约。")

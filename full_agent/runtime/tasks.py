"""最小后台任务门面：提交、状态、取消和恢复依赖同一持久化检查点。"""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import Lock
from typing import Callable

from .agent import Agent
from .models import AgentState, RunStatus


@dataclass(frozen=True)
class TaskStatus:
    run_id: str
    status: RunStatus
    stop_reason: str | None
    final_answer: str | None
    updated_at: str | None = None


class BackgroundTaskService:
    """Agent factory 应创建独立依赖实例；SQLite 检查点负责跨线程状态。"""

    def __init__(self, agent_factory: Callable[[], Agent], store, *, max_workers: int = 2):
        if not callable(agent_factory):
            raise ValueError("后台任务必须提供 Agent factory")
        if not all(hasattr(store, name) for name in ("load", "request_cancel")):
            raise ValueError("后台任务存储必须支持 load 与 request_cancel")
        self.agent_factory, self.store = agent_factory, store
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agent-task")
        self._futures: dict[str, Future] = {}
        self._lock = Lock()

    def _run(self, run_id: str, operation: str) -> AgentState:
        agent = self.agent_factory()
        if operation == "resume":
            return agent.resume(run_id)
        if operation == "submit":
            return agent.run(self.store.load(run_id))
        raise ValueError("未知后台任务操作")

    def _start(self, run_id: str, operation: str, before_submit=None) -> Future:
        with self._lock:
            if run_id in self._futures and not self._futures[run_id].done():
                raise RuntimeError("任务已在运行")
            if before_submit is not None:
                before_submit()
            future = self.executor.submit(self._run, run_id, operation)
            self._futures[run_id] = future
            return future

    def submit(self, state: AgentState) -> Future:
        return self._start(
            state.context.run_id, "submit", before_submit=lambda: self.store.save(state)
        )

    def resume(self, run_id: str) -> Future:
        return self._start(run_id, "resume")

    def cancel(self, run_id: str, reason: str = "user_cancelled") -> None:
        self.store.request_cancel(run_id, reason)

    def status(self, run_id: str) -> TaskStatus:
        state = self.store.load(run_id)
        updated = None
        if hasattr(self.store, "list_runs"):
            updated = next(
                (row["updated_at"] for row in self.store.list_runs(limit=1000)
                 if row["run_id"] == run_id),
                None,
            )
        return TaskStatus(
            run_id, state.status, state.stop_reason, state.final_answer, updated
        )

    def wait(self, run_id: str):
        future = self._futures.get(run_id)
        return future.result() if future is not None else self.store.load(run_id)

    def shutdown(self, wait: bool = True) -> None:
        self.executor.shutdown(wait=wait, cancel_futures=False)

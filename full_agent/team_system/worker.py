"""将队列任务桥接到既有 Agent Runtime，独立状态、权限、上下文和检查点。"""

from copy import copy
from dataclasses import replace
import json
import logging
from threading import Event, Thread

from ..core.models import ExecutionContext
from ..runtime.agent import Agent
from ..runtime.execution import ModelStepExecutor
from ..runtime.leases import RuntimeLeaseUnavailable
from ..runtime.models import AgentState, RunStatus
from ..runtime.sqlite_store import SQLiteCheckpointStore
from ..tool_system.executor import ToolExecutor
from ..tool_system.policy import ToolPolicy
from ..tool_system.registry import ToolRegistry
from .context import DEPENDENCY_TOOL, DependencyContext
from .models import AgentTask, LeaseLost

logger = logging.getLogger(__name__)


class TeamEventSink:
    def __init__(self, sink, team_id, task_id, agent_id, message_id):
        self.sink = sink
        self.metadata = {"team_run_id": team_id, "task_id": task_id,
                         "agent_id": agent_id, "message_id": message_id}

    def emit(self, event):
        if self.sink is not None:
            self.sink.emit(replace(event, payload={**event.payload, **self.metadata},
                                   parent_span_id=event.parent_span_id or self.metadata["message_id"]))


class DeliveryCheckpointStore:
    """在 Runtime 已有取消边界检查消息所有权，不把旧 owner 的取消传播给新 owner。"""

    def __init__(self, checkpoints, bus, delivery, lost):
        self.checkpoints, self.bus, self.delivery, self.lost = checkpoints, bus, delivery, lost

    def __getattr__(self, name):
        return getattr(self.checkpoints, name)

    def is_cancel_requested(self, run_id):
        if self.lost.is_set():
            raise LeaseLost("消息所有权已失效")
        team = self.bus.store.team(self.delivery.team_id)
        if team["status"] != "running" or team["deadline"] <= self.bus.store.clock():
            return True
        self.bus.renew(self.delivery)
        return self.checkpoints.is_cancel_requested(run_id)

    def save_checked(self, state, owner_id):
        if self.lost.is_set():
            raise LeaseLost("消息所有权已失效")
        # 团队取消时允许 Runtime 保存取消终态；消息换 owner 时禁止旧执行者继续保存。
        with self.bus.store.transaction() as db:
            row = db.execute("SELECT lease_token,lease_until FROM messages WHERE message_id=?",
                             (self.delivery.message_id,)).fetchone()
            if row is None or row["lease_token"] != self.delivery.lease_token:
                raise LeaseLost("消息已被另一个执行者领取")
            team = db.execute("SELECT status FROM teams WHERE team_id=?", (self.delivery.team_id,)).fetchone()
            if team["status"] == "running" and row["lease_until"] <= self.bus.store.clock():
                raise LeaseLost("消息租约已到期")
            self.checkpoints.save_checked(state, owner_id)

    def cancel_reason(self, run_id):
        return "team_cancelled_or_delivery_lost"


class WorkerRunner:
    def __init__(self, registry, bus, checkpoint_path, *, events=None):
        self.registry, self.bus, self.store = registry, bus, bus.store
        self.checkpoint_path, self.events = checkpoint_path, events

    def _configure(self, agent, descriptor, task, dependency, checkpoints, events, remaining):
        if not isinstance(agent, Agent) or not isinstance(agent.services.execution, ModelStepExecutor):
            raise ValueError("Worker factory 必须返回使用 ModelStepExecutor 的独立 Agent")
        execution = copy(agent.services.execution)
        original = execution.tools
        if not isinstance(original, ToolExecutor):
            raise ValueError("Worker 必须使用受控 ToolExecutor")
        available = {spec.name: spec for spec in original.list_specs()}
        if not descriptor.tool_names <= available.keys():
            raise ValueError("能力登记的工具没有实际接入 Worker")
        if DEPENDENCY_TOOL.name in available:
            raise ValueError("read_team_artifact 是团队保留工具名")
        selected = task.allowed_tools
        if any(available[name].permission not in task.allowed_permissions for name in selected):
            raise ValueError("任务工具超出授权权限")
        tools = copy(original)
        tools.policy = ToolPolicy(selected, task.allowed_permissions)
        tools.events = events
        # 每次运行复制注册表，避免向另一个 Worker 泄漏依赖读取 handler。
        tools.registry = ToolRegistry()
        for name in selected:
            registered = original.registry.get(name)
            tools.register(registered.spec, registered.handler)
        if dependency.items:
            if "read_only" not in task.allowed_permissions:
                raise ValueError("读取依赖需要 read_only 权限")
            tools.register(DEPENDENCY_TOOL, dependency.read)
            tools.policy = ToolPolicy(selected | {DEPENDENCY_TOOL.name}, task.allowed_permissions)
        execution.tools = tools
        previous_provider = execution.context_provider

        def provider(context, task_spec, step):
            items = list(dependency.items)
            if previous_provider is not None:
                items.extend(previous_provider(context, task_spec, step))
            return items

        execution.context_provider = provider
        services = replace(agent.services, execution=execution, checkpoints=checkpoints, events=events)
        limits = replace(task.limits, max_seconds=remaining)
        return Agent(services, limits)

    def run_one(self, agent_id, team_id):
        delivery = self.bus.claim(agent_id, team_id)
        if delivery is None:
            return False
        team = self.store.team(team_id)
        row = next(row for row in self.store.tasks(team_id) if row["task_id"] == delivery.task_id)
        policy = json.loads(team["policy"])
        stop, lost = Event(), Event()

        def heartbeat():
            while not stop.wait(policy["lease_seconds"] / 3):
                try:
                    self.bus.renew(delivery)
                except Exception:
                    lost.set()
                    return

        thread = Thread(target=heartbeat, daemon=True, name="team-message-lease")
        thread.start()
        checkpoints = None
        worker_agent = None
        try:
            task = AgentTask.from_dict(json.loads(row["spec"]))
            remaining = min(team["deadline"], row["execution_deadline"]) - self.store.clock()
            if remaining <= 0:
                self.bus.complete(delivery, {"status": "exhausted", "reason": "deadline"})
                return True
            descriptor, factory = self.registry.get(agent_id)
            from .router import AgentRouter
            if AgentRouter.mismatch(descriptor, task):
                raise ValueError("Worker 能力登记与已路由任务不一致")
            dependency = DependencyContext(self.store, team_id, task, policy["dependency_chars"])
            # SQLite 初次 WAL/schema 初始化串行执行，后续运行使用独立连接。
            with self.store.lock:
                checkpoints = SQLiteCheckpointStore(self.checkpoint_path)
            scoped_store = DeliveryCheckpointStore(checkpoints, self.bus, delivery, lost)
            events = TeamEventSink(self.events, team_id, task.task_id, agent_id, delivery.message_id)
            worker_agent = factory()
            agent = self._configure(worker_agent, descriptor, task, dependency, scoped_store, events, remaining)
            context = ExecutionContext(team["user_id"], row["run_id"], row["run_id"])
            with self.store.transaction() as db:
                self.bus._owned(db, delivery)
                try:
                    previous = checkpoints.load(row["run_id"])
                except KeyError:
                    checkpoints.save(AgentState(context, task.task))
                    previous = checkpoints.load(row["run_id"])
            if previous.context != context or previous.task != task.task:
                raise ValueError("检查点归属或任务契约不匹配")
            # 即使第一次运行也先落下初始检查点，再走同一个恢复入口。
            state = agent.resume(row["run_id"])
            result = {"status": state.status.value, "reason": state.stop_reason,
                      "run_id": row["run_id"], "model_calls": state.model_call_count,
                      "tool_calls": state.tool_call_count,
                      "verification_reports": len(state.task_reports)}
            content = state.final_answer if state.status == RunStatus.COMPLETED else None
            if state.status == RunStatus.COMPLETED and content is None:
                raise ValueError("已完成任务缺少产物")
            self.bus.complete(delivery, result, content)
        except LeaseLost:
            # 旧 owner 不能覆盖新 owner 的状态，消息由恢复流程继续处理。
            pass
        except RuntimeLeaseUnavailable:
            try:
                self.bus.release_busy(delivery)
            except LeaseLost:
                pass
        except Exception as error:
            try:
                self.bus.complete(delivery, {"status": "failed", "reason": type(error).__name__})
            except LeaseLost:
                pass
        finally:
            stop.set()
            thread.join()
            if checkpoints is not None:
                checkpoints.close()
            close_resources = getattr(worker_agent, "close_resources", None)
            if callable(close_resources):
                try:
                    close_resources()
                except Exception:
                    # 清理失败不能重放已提交工具或产物；记录诊断供宿主修复。
                    logger.exception("Worker 依赖资源关闭失败")
        return True

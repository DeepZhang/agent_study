"""应用门面负责身份、会话和持久化任务；执行委托给现有 Runtime。"""

from dataclasses import asdict, replace
from pathlib import Path
from threading import get_ident
from time import time
from uuid import uuid4

from ..core.models import ExecutionContext, SourceRef
from ..memory_system.manager import identifier
from ..memory_system.models import MemoryRecord
from ..runtime.agent import Agent, TERMINAL
from ..runtime.models import AgentState, RunLimits
from .learning import (DEFAULT_QUESTION, PROFILE_KEY, LearningProfile,
                       create_learning_task, task_contract)


class AgentApplication:
    """单用户同步门面；执行依赖在创建线程使用，status/cancel 仅访问线程安全检查点。"""

    def __init__(self, *, user_id, mode, directory, services, memory, rag, events, close_resources):
        self.user_id, self.mode, self.directory = user_id, mode, Path(directory)
        self.services, self.memory, self.rag, self.events = services, memory, rag, events
        self.store = services.checkpoints
        self._close_resources = close_resources
        self._thread_id = get_ident()
        self._closed = False

    def _ensure_open(self, *, execution=False):
        if self._closed:
            raise RuntimeError("应用已关闭")
        if execution and get_ident() != self._thread_id:
            raise RuntimeError("执行、入库、档案操作须使用创建应用的线程；后台执行应创建独立应用")

    def _profile(self):
        records = self.memory.recall(self.user_id, "", 1, kind="profile", fact_key=PROFILE_KEY)
        if not records:
            raise ValueError("尚无学习档案，请先显式设置已学主题和每日学习时间")
        return records[0]

    def remember_profile(self, profile: LearningProfile):
        """只有调用方明确提交的信息进入长期档案，生成计划不会被当成已学进度。"""
        self._ensure_open(execution=True)
        if not isinstance(profile, LearningProfile):
            raise TypeError("需要 LearningProfile")
        records = self.memory.recall(self.user_id, "", 1, kind="profile", fact_key=PROFILE_KEY)
        previous = records[0] if records else None
        value = asdict(profile)
        value["completed_topics"] = list(profile.completed_topics)
        if previous is not None and previous.value == value:
            return previous
        record = MemoryRecord(
            self.user_id, "用户确认的 Agent 学习进度：已学主题 " + "、".join(profile.completed_topics)
            + f"；每日可学习 {profile.daily_minutes} 分钟。",
            "profile", SourceRef(str(uuid4()), "explicit_user_profile"), fact_key=PROFILE_KEY, value=value,
            **({"memory_id": previous.memory_id} if previous else {}),
        )
        stored = self.memory.remember(record,
            expected_version_id=previous.version_id if previous else None)
        self.memory.process_index_jobs()
        return stored

    def ingest(self, path):
        self._ensure_open(execution=True)
        return self.rag.ingest(Path(path))

    def submit(self, question=DEFAULT_QUESTION, *, session_id=None, limits=None):
        """保存待执行任务，不请求模型；新进程可凭 run_id 恢复。"""
        self._ensure_open(execution=True)
        session_id = session_id or str(uuid4())
        identifier(session_id)
        limits = limits if limits is not None else RunLimits()
        if not isinstance(limits, RunLimits):
            raise TypeError("limits 必须为 RunLimits")
        task = create_learning_task(question, self._profile(), limits, self.mode)
        context = ExecutionContext(self.user_id, session_id, str(uuid4()))
        self.memory.open_session(self.user_id, session_id)
        self.memory.start_run(self.user_id, session_id, context.run_id)
        state = AgentState(context, task)
        self.store.save(state)
        self.memory.append_message(self.user_id, session_id,
            {"role": "user", "content": question, "type": "application_input"},
            message_id=f"application:{context.run_id}:user", run_id=context.run_id)
        return state

    def run(self, question=DEFAULT_QUESTION, *, session_id=None, limits=None):
        return self.resume(self.submit(question, session_id=session_id, limits=limits).context.run_id)

    def status(self, run_id):
        self._ensure_open()
        identifier(run_id)
        state = self.store.load(run_id)
        if state.context.user_id != self.user_id:
            raise KeyError("任务不存在或不可访问")
        return state

    def cancel(self, run_id, reason="user_cancelled"):
        state = self.status(run_id)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
            raise ValueError("取消原因须为 1~200 字符")
        if state.status not in TERMINAL:
            self.store.request_cancel(run_id, reason)

    def resume(self, run_id):
        self._ensure_open(execution=True)
        state = self.status(run_id)
        contract = task_contract(state.task)
        if contract["mode"] != self.mode:
            raise ValueError("任务模式不匹配，真实任务必须显式使用 --live 恢复")
        if state.status not in TERMINAL:
            current = self.memory.get(self.user_id, contract["profile_ref"]["memory_id"])
            if not current.active or current.version_id != contract["profile_ref"]["version_id"]:
                raise ValueError("学习档案已变更或遗忘，请重新提交任务")
            limits = RunLimits(**contract["limits"])
            remaining = max(1e-9, min(limits.max_seconds, contract["deadline_at"] - time()))
            state = Agent(self.services, replace(limits, max_seconds=remaining)).resume(run_id)
        if state.final_answer is not None:
            self.memory.append_message(self.user_id, state.context.session_id,
                {"role": "assistant", "content": state.final_answer, "type": "application_output"},
                message_id=f"application:{run_id}:assistant", run_id=run_id)
        return state

    def close(self):
        if not self._closed:
            self._ensure_open(execution=True)
            self._close_resources()
            self._closed = True

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *_):
        self.close()

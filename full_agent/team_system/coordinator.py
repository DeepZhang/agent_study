"""宿主提供 DAG，Coordinator 持久化调度和取消，每个节点使用独立 Runtime 验收。"""

from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import asdict
import json
from time import sleep
from uuid import uuid4

from ..core.models import AgentEvent
from .models import AgentTask, TeamPolicy, identifier
from .store import encode


class TeamCoordinator:
    def __init__(self, router, runner, *, events=None):
        self.router, self.runner = router, runner
        self.bus, self.store, self.events = router.bus, router.store, events

    def _emit(self, team_id, name, payload):
        if self.events is not None:
            try:
                span_id = payload.get("message_id", team_id)
                self.events.emit(AgentEvent(team_id, name, {"team_run_id": team_id, **payload},
                                            span_id=span_id,
                                            parent_span_id=team_id if span_id != team_id else None))
            except Exception:
                pass

    def submit(self, tasks, *, user_id, session_id, team_id=None, policy=None):
        policy = policy or TeamPolicy()
        tasks = tuple(tasks)
        team_id = team_id or str(uuid4())
        for value in (team_id, user_id, session_id):
            identifier(value)
        if not tasks or len(tasks) > policy.max_tasks or any(not isinstance(t, AgentTask) for t in tasks):
            raise ValueError("任务列表为空、过长或类型错误")
        by_id = {task.task_id: task for task in tasks}
        if len(by_id) != len(tasks):
            raise ValueError("子任务 ID 重复")
        for task in tasks:
            if not set(task.depends_on) <= by_id.keys():
                raise ValueError("未知依赖")
            if not self.router.compatible(task):
                raise ValueError("没有符合能力与权限条件的 Worker: " + task.task_id)
        remaining = set(by_id)
        while remaining:
            ready = {key for key in remaining if not set(by_id[key].depends_on) & remaining}
            if not ready:
                raise ValueError("任务依赖成环")
            remaining -= ready
        if sum(t.limits.max_model_calls for t in tasks) > policy.max_model_calls:
            raise ValueError("子任务模型调用预留总额超过团队预算")
        if sum(t.limits.max_tool_calls for t in tasks) > policy.max_tool_calls:
            raise ValueError("子任务工具调用预留总额超过团队预算")
        manifest = encode([task.to_dict() for task in tasks])
        policy_json = encode(asdict(policy))
        with self.store.transaction() as db:
            previous = db.execute("SELECT * FROM teams WHERE team_id=?", (team_id,)).fetchone()
            if previous is not None:
                if (previous["manifest"], previous["policy"], previous["user_id"], previous["session_id"]) != (
                        manifest, policy_json, user_id, session_id):
                    raise ValueError("同一 team_id 不能更换任务或归属")
                return team_id
            db.execute("""INSERT INTO teams(team_id,user_id,session_id,manifest,policy,deadline)
                VALUES(?,?,?,?,?,?)""", (team_id, user_id, session_id, manifest, policy_json,
                                        self.store.clock() + policy.max_seconds))
            for task in tasks:
                db.execute("INSERT INTO tasks(team_id,task_id,spec,run_id) VALUES(?,?,?,?)",
                           (team_id, task.task_id, encode(task.to_dict()), str(uuid4())))
        self._emit(team_id, "team.submitted", {"task_ids": list(by_id)})
        return team_id

    def cancel(self, team_id):
        with self.store.transaction() as db:
            db.execute("UPDATE teams SET status='cancelled' WHERE team_id=? AND status='running'", (team_id,))
            db.execute("""UPDATE tasks SET status='cancelled' WHERE team_id=?
                AND status='pending'""", (team_id,))
        self.bus.recover_expired()
        self._emit(team_id, "team.cancelled", {})

    def tick(self, team_id):
        """单轮协调，适用于外部事件循环。任务和消息状态都是数据库中的事实。"""
        team = self.store.team(team_id)
        if team["status"] != "running":
            return self.status(team_id)
        if team["deadline"] <= self.store.clock():
            self.cancel(team_id)
            return self.status(team_id)
        self.bus.recover_expired()
        with self.store.transaction() as db:
            rows = db.execute("SELECT * FROM tasks WHERE team_id=?", (team_id,)).fetchall()
            statuses = {row["task_id"]: row["status"] for row in rows}
            for row in rows:
                if row["status"] == "pending":
                    task = AgentTask.from_dict(json.loads(row["spec"]))
                    if any(statuses[parent] in {"failed", "cancelled", "exhausted", "blocked", "waiting_user"}
                           for parent in task.depends_on):
                        db.execute("UPDATE tasks SET status='blocked' WHERE team_id=? AND task_id=?",
                                   (team_id, row["task_id"]))
        for row in self.store.tasks(team_id):
            route = self.router.dispatch(team_id, row["task_id"])
            if route is not None:
                self._emit(team_id, "team.routed", {"task_id": row["task_id"], **route})
        with self.store.transaction() as db:
            statuses = [row[0] for row in db.execute("SELECT status FROM tasks WHERE team_id=?", (team_id,))]
            if not any(status in {"pending", "queued", "running"} for status in statuses):
                status = "completed" if all(s == "completed" for s in statuses) else "failed"
                db.execute("UPDATE teams SET status=? WHERE team_id=? AND status='running'", (status, team_id))
        return self.status(team_id)

    def status(self, team_id):
        team = self.store.team(team_id)
        rows = self.store.tasks(team_id)
        return {"team_id": team_id, "status": team["status"], "deadline": team["deadline"],
                "tasks": [{"task_id": row["task_id"], "status": row["status"],
                           "agent_id": row["agent_id"], "run_id": row["run_id"],
                           "result": json.loads(row["result"]) if row["result"] else None} for row in rows]}

    def run(self, team_id):
        """有限线程池驱动已注册的本地 Workers；重启后传原 team_id 即可恢复。"""
        policy = TeamPolicy(**json.loads(self.store.team(team_id)["policy"]))
        futures = set()
        with ThreadPoolExecutor(max_workers=policy.max_parallel, thread_name_prefix="team-worker") as pool:
            while True:
                for future in list(futures):
                    if future.done():
                        future.result()
                        futures.remove(future)
                snapshot = self.tick(team_id)
                if snapshot["status"] != "running":
                    for future in futures:
                        future.result()
                    return self.status(team_id)
                queued = [row for row in snapshot["tasks"] if row["status"] == "queued"]
                slots = policy.max_parallel - len(futures)
                for row in queued[:slots]:
                    futures.add(pool.submit(self.runner.run_one, row["agent_id"], team_id))
                if futures:
                    wait(futures, timeout=0.1, return_when=FIRST_COMPLETED)
                else:
                    sleep(0.05)

    def resume(self, team_id):
        return self.run(team_id)

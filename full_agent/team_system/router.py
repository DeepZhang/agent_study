"""确定性能力匹配与负载分配；路由日志保留每个候选的排除原因。"""

import json

from .models import AgentTask


class AgentRouter:
    def __init__(self, registry, bus):
        self.registry, self.bus, self.store = registry, bus, bus.store

    @staticmethod
    def mismatch(worker, task):
        reasons = []
        if worker.role != task.role:
            reasons.append("role")
        if not task.required_capabilities <= worker.capabilities:
            reasons.append("capabilities")
        if not task.allowed_tools <= worker.tool_names:
            reasons.append("tools")
        if not task.allowed_permissions <= worker.permissions:
            reasons.append("permissions")
        return reasons

    def compatible(self, task):
        return [worker for worker in self.registry.descriptors() if not self.mismatch(worker, task)]

    def dispatch(self, team_id, task_id):
        # BEGIN IMMEDIATE 将负载读取、占位和入队串成一个原子操作。
        with self.store.transaction() as db:
            team = db.execute("SELECT * FROM teams WHERE team_id=?", (team_id,)).fetchone()
            if team is None:
                raise KeyError(team_id)
            row = db.execute("SELECT * FROM tasks WHERE team_id=? AND task_id=?", (team_id, task_id)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["status"] != "pending" or team["status"] != "running" or team["deadline"] <= self.store.clock():
                return None
            task = AgentTask.from_dict(json.loads(row["spec"]))
            for dependency in task.depends_on:
                parent = db.execute("SELECT status FROM tasks WHERE team_id=? AND task_id=?",
                                    (team_id, dependency)).fetchone()
                if parent is None or parent["status"] != "completed":
                    return None
            reservations = db.execute("""SELECT m.recipient,m.team_id,t.spec FROM messages m
                JOIN tasks t ON m.team_id=t.team_id AND m.task_id=t.task_id
                WHERE m.kind='task.request' AND m.status IN ('queued','leased')""").fetchall()
            policy = json.loads(team["policy"])
            if sum(r["team_id"] == team_id for r in reservations) >= policy["max_parallel"]:
                return None
            # 第一版对所有带写权限的任务保守串行，避免共用 workspace 的写冲突。
            active_writer = any(set(json.loads(r["spec"])["allowed_permissions"]) - {"read_only"}
                                for r in reservations)
            if active_writer or (task.allowed_permissions - {"read_only"} and reservations):
                return None
            candidates, excluded = [], {}
            for worker in self.registry.descriptors():
                reasons = self.mismatch(worker, task)
                load = sum(r["recipient"] == worker.agent_id for r in reservations)
                if load >= worker.max_concurrency:
                    reasons.append("capacity")
                if reasons:
                    excluded[worker.agent_id] = reasons
                else:
                    candidates.append((load / worker.max_concurrency, worker.agent_id))
            if not candidates:
                return None
            _, agent_id = min(candidates)
            route = {"agent_id": agent_id, "excluded": excluded,
                     "strategy": "lowest_load_then_agent_id", "run_id": row["run_id"]}
            db.execute("UPDATE tasks SET status='queued',agent_id=? WHERE team_id=? AND task_id=?",
                       (agent_id, team_id, task_id))
            route["message_id"] = self.bus.publish_request(db, team_id, task_id, agent_id, route)
            return route

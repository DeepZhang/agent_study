"""SQLite 专用收件箱。事务保证领取、租约 fencing 和结果回信的一致性。"""

import hashlib
import json
from uuid import uuid4

from .models import Delivery, LeaseLost
from .store import encode


class SQLiteMessageBus:
    def __init__(self, store):
        self.store = store

    def publish_request(self, db, team_id, task_id, recipient, payload):
        """Router 在已占位的同一事务中调用；任务 ID 是稳定幂等键。"""
        message_id = str(uuid4())
        db.execute("""INSERT INTO messages
            (message_id,team_id,task_id,sender,recipient,kind,payload,created_at)
            VALUES(?,?,?,'coordinator',?,'task.request',?,?)""",
                   (message_id, team_id, task_id, recipient, encode(payload), self.store.clock()))
        return message_id

    def _finish(self, db, message, result, content=None):
        result = dict(result)
        if content is not None:
            if not isinstance(content, str) or len(content.encode()) > 1024 * 1024:
                raise ValueError("单份产物必须是不超过 1 MiB 的文本")
            artifact_id = str(uuid4())
            digest = hashlib.sha256(content.encode()).hexdigest()
            db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?)", (
                artifact_id, message["team_id"], message["task_id"], content, digest))
            result["artifact"] = {"artifact_id": artifact_id, "sha256": digest}
            result["summary"] = content[:1000]
        payload = encode(result)
        db.execute("UPDATE tasks SET status=?,result=? WHERE team_id=? AND task_id=?",
                   (result["status"], payload, message["team_id"], message["task_id"]))
        db.execute("UPDATE messages SET status='done' WHERE message_id=?", (message["message_id"],))
        db.execute("""INSERT INTO messages
            (message_id,team_id,task_id,sender,recipient,kind,correlation_id,payload,created_at)
            VALUES(?,?,?,?,'coordinator','task.result',?,?,?)""",
                   (str(uuid4()), message["team_id"], message["task_id"], message["recipient"],
                    message["message_id"], payload, self.store.clock()))

    def recover_expired(self):
        """过期投递复用同一个 run_id；恢复策略由 Runtime 检查点决定。"""
        now = self.store.clock()
        with self.store.transaction() as db:
            rows = db.execute("""SELECT m.*,t.policy,t.status AS team_status,t.deadline
                FROM messages m JOIN teams t USING(team_id)
                WHERE m.kind='task.request' AND m.status IN ('queued','leased')
                AND (t.status!='running' OR t.deadline<=? OR
                     (m.status='leased' AND m.lease_until<=?))""", (now, now)).fetchall()
            for row in rows:
                policy = json.loads(row["policy"])
                if row["team_status"] != "running" or row["deadline"] <= now:
                    self._finish(db, row, {"status": "cancelled", "reason": "team_stopped_or_deadline"})
                elif row["attempt"] >= policy["max_deliveries"]:
                    self._finish(db, row, {"status": "failed", "reason": "delivery_limit"})
                else:
                    db.execute("""UPDATE messages SET status='queued',lease_token=NULL,lease_until=NULL
                        WHERE message_id=?""", (row["message_id"],))
                    db.execute("UPDATE tasks SET status='queued' WHERE team_id=? AND task_id=?",
                               (row["team_id"], row["task_id"]))

    def claim(self, agent_id, team_id):
        self.recover_expired()
        now = self.store.clock()
        with self.store.transaction() as db:
            row = db.execute("""SELECT m.*,t.policy FROM messages m JOIN teams t USING(team_id)
                WHERE m.recipient=? AND m.team_id=? AND m.kind='task.request'
                AND m.status='queued' AND t.status='running' AND t.deadline>?
                ORDER BY m.created_at,m.message_id LIMIT 1""", (agent_id, team_id, now)).fetchone()
            if row is None:
                return None
            token = str(uuid4())
            ttl = json.loads(row["policy"])["lease_seconds"]
            db.execute("""UPDATE messages SET status='leased',attempt=attempt+1,
                lease_token=?,lease_until=? WHERE message_id=?""", (token, now + ttl, row["message_id"]))
            db.execute("UPDATE tasks SET status='running' WHERE team_id=? AND task_id=?", (team_id, row["task_id"]))
            task = db.execute("SELECT spec FROM tasks WHERE team_id=? AND task_id=?",
                              (team_id, row["task_id"])).fetchone()
            db.execute("""UPDATE tasks SET execution_deadline=COALESCE(execution_deadline,?)
                WHERE team_id=? AND task_id=?""",
                       (now + json.loads(task["spec"])["limits"]["max_seconds"], team_id, row["task_id"]))
            return Delivery(row["message_id"], team_id, row["task_id"], agent_id, token, row["attempt"] + 1)

    def _owned(self, db, delivery):
        row = db.execute("""SELECT * FROM messages WHERE message_id=? AND team_id=? AND task_id=?
            AND recipient=? AND lease_token=? AND status='leased' AND lease_until>?""",
                         (delivery.message_id, delivery.team_id, delivery.task_id, delivery.agent_id,
                          delivery.lease_token, self.store.clock())).fetchone()
        if row is None:
            raise LeaseLost("消息租约已失效，拒绝旧 Worker 的写入")
        return row

    def renew(self, delivery):
        with self.store.transaction() as db:
            self._owned(db, delivery)
            team = db.execute("SELECT * FROM teams WHERE team_id=?", (delivery.team_id,)).fetchone()
            if team["status"] != "running" or team["deadline"] <= self.store.clock():
                raise LeaseLost("团队已取消或到期")
            ttl = json.loads(team["policy"])["lease_seconds"]
            db.execute("UPDATE messages SET lease_until=? WHERE message_id=?",
                       (self.store.clock() + ttl, delivery.message_id))

    def release_busy(self, delivery):
        """Runtime 仍被原执行者持有时释放消息，不消耗一次真正的执行尝试。"""
        with self.store.transaction() as db:
            self._owned(db, delivery)
            db.execute("""UPDATE messages SET status='queued',attempt=attempt-1,
                lease_token=NULL,lease_until=NULL WHERE message_id=?""", (delivery.message_id,))
            db.execute("UPDATE tasks SET status='queued' WHERE team_id=? AND task_id=?",
                       (delivery.team_id, delivery.task_id))

    def complete(self, delivery, result, content=None):
        if result.get("status") not in {"completed", "failed", "cancelled", "exhausted", "waiting_user"}:
            raise ValueError("非法 Worker 终态")
        if result["status"] == "completed" and (not isinstance(content, str) or not content.strip()):
            raise ValueError("成功结果必须包含实际产物")
        with self.store.transaction() as db:
            # 同一 owner 的重复完成回调直接返回，不重复发布产物和回信。
            previous = db.execute("SELECT * FROM messages WHERE message_id=?", (delivery.message_id,)).fetchone()
            if (previous is not None and previous["status"] == "done"
                    and previous["lease_token"] == delivery.lease_token
                    and previous["recipient"] == delivery.agent_id
                    and previous["team_id"] == delivery.team_id and previous["task_id"] == delivery.task_id):
                return
            row = self._owned(db, delivery)
            team = db.execute("SELECT status,deadline FROM teams WHERE team_id=?", (delivery.team_id,)).fetchone()
            if team["status"] != "running" or team["deadline"] <= self.store.clock():
                result, content = {"status": "cancelled", "reason": "team_stopped_or_deadline"}, None
            self._finish(db, row, result, content)

    def results(self, team_id):
        with self.store.lock:
            rows = self.store.db.execute("""SELECT * FROM messages WHERE team_id=?
                AND recipient='coordinator' AND kind='task.result' ORDER BY created_at""", (team_id,)).fetchall()
            return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

"""SQLite 是记忆原文、归属、版本和有效状态的依据。所有修改使用显式事务。"""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from ..core.models import SourceRef
from .errors import MemoryConflict, MemoryNotFound
from .models import ConversationMessage, MemoryRecord, WorkingMemory


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
 session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(session_id, user_id)
);
CREATE TABLE IF NOT EXISTS working_memories (
 run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, user_id TEXT NOT NULL,
 facts_json TEXT NOT NULL, questions_json TEXT NOT NULL, sources_json TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
 FOREIGN KEY(session_id,user_id) REFERENCES sessions(session_id,user_id)
);
CREATE TABLE IF NOT EXISTS conversation_messages (
 message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT,
 sequence INTEGER NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(session_id,sequence),
 FOREIGN KEY(session_id) REFERENCES sessions(session_id),
 FOREIGN KEY(run_id) REFERENCES working_memories(run_id)
);
CREATE TABLE IF NOT EXISTS memories (
 memory_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL,
 fact_key TEXT, current_version_id TEXT REFERENCES memory_versions(version_id),
 active INTEGER NOT NULL CHECK(active IN (0,1)), content_hash TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS memory_fact ON memories(user_id,kind,fact_key)
 WHERE fact_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS memory_owner ON memories(user_id,active,kind);
CREATE UNIQUE INDEX IF NOT EXISTS memory_content ON memories(user_id,kind,content_hash)
 WHERE fact_key IS NULL AND active=1;
CREATE TABLE IF NOT EXISTS memory_versions (
 version_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL REFERENCES memories(memory_id),
 version INTEGER NOT NULL, content TEXT NOT NULL, value_json TEXT NOT NULL,
 source_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(memory_id,version)
);
CREATE TABLE IF NOT EXISTS memory_index_jobs (
 job_id INTEGER PRIMARY KEY AUTOINCREMENT, version_id TEXT NOT NULL REFERENCES memory_versions(version_id),
 index_name TEXT NOT NULL, operation TEXT NOT NULL CHECK(operation IN ('upsert','delete')),
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','done','failed')),
 attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT NOT NULL,
 last_error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(version_id,index_name,operation)
);
CREATE INDEX IF NOT EXISTS pending_memory_jobs ON memory_index_jobs(index_name,status,next_retry_at);
"""


class SQLiteMemoryStore:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.connection.close()
            raise ValueError("不支持的记忆数据库版本")
        self.connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=1;\nCOMMIT;")

    @contextmanager
    def transaction(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self.connection.close()

    def _session(self, user_id: str, session_id: str):
        row = self.connection.execute("SELECT * FROM sessions WHERE user_id=? AND session_id=?",
                                      (user_id, session_id)).fetchone()
        if row is None:
            raise MemoryNotFound("会话不存在或不可访问")
        return row

    def _run(self, user_id: str, run_id: str):
        row = self.connection.execute("SELECT * FROM working_memories WHERE user_id=? AND run_id=?",
                                      (user_id, run_id)).fetchone()
        if row is None:
            raise MemoryNotFound("任务不存在或不可访问")
        return row

    def open_session(self, user_id: str, session_id: str) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,?)", (session_id, user_id, now()))
            self._session(user_id, session_id)

    def start_run(self, user_id: str, session_id: str, run_id: str) -> None:
        with self.transaction() as db:
            self._session(user_id, session_id)
            db.execute("INSERT OR IGNORE INTO working_memories VALUES(?,?,?,?,?,?,?,?)",
                       (run_id, session_id, user_id, "{}", "[]", "[]", 0, now(),))
            if self._run(user_id, run_id)["session_id"] != session_id:
                raise MemoryConflict("任务已绑定到其他会话")

    @staticmethod
    def _message(row) -> ConversationMessage:
        return ConversationMessage(row["message_id"], row["session_id"], row["run_id"],
                                   row["sequence"], json.loads(row["payload_json"]), row["created_at"])

    def append_message(self, user_id: str, session_id: str, payload: dict, *,
                       message_id: str, run_id: str | None) -> ConversationMessage:
        encoded = json_text(payload)
        with self.transaction() as db:
            self._session(user_id, session_id)
            if run_id is not None and self._run(user_id, run_id)["session_id"] != session_id:
                raise MemoryConflict("消息任务与会话不匹配")
            old = db.execute("SELECT * FROM conversation_messages WHERE message_id=?", (message_id,)).fetchone()
            if old:
                if (old["session_id"], old["run_id"], old["payload_json"]) != (session_id, run_id, encoded):
                    raise MemoryConflict("消息 ID 已用于其他交互，不能重写原始记录")
                return self._message(old)
            sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM conversation_messages WHERE session_id=?",
                                  (session_id,)).fetchone()[0]
            db.execute("INSERT INTO conversation_messages VALUES(?,?,?,?,?,?)",
                       (message_id, session_id, run_id, sequence, encoded, now()))
            return self._message(db.execute("SELECT * FROM conversation_messages WHERE message_id=?", (message_id,)).fetchone())

    def get_conversation(self, user_id: str, session_id: str, after_sequence: int, limit: int):
        self._session(user_id, session_id)
        rows = self.connection.execute("""SELECT * FROM conversation_messages
            WHERE session_id=? AND sequence>? ORDER BY sequence LIMIT ?""", (session_id, after_sequence, limit))
        return [self._message(row) for row in rows]

    def read_working(self, user_id: str, run_id: str) -> WorkingMemory:
        row = self._run(user_id, run_id)
        return WorkingMemory(run_id, json.loads(row["facts_json"]), json.loads(row["questions_json"]),
                             [SourceRef(**source) for source in json.loads(row["sources_json"])], row["revision"])

    def save_working(self, user_id: str, memory: WorkingMemory) -> WorkingMemory:
        with self.transaction() as db:
            self._run(user_id, memory.run_id)
            for source in memory.sources:
                self._check_source(user_id, source)
            result = db.execute("""UPDATE working_memories SET facts_json=?,questions_json=?,sources_json=?,
                revision=revision+1,updated_at=? WHERE user_id=? AND run_id=? AND revision=?""",
                (json_text(memory.facts), json_text(memory.open_questions), json_text([asdict(s) for s in memory.sources]),
                 now(), user_id, memory.run_id, memory.revision))
            if result.rowcount != 1:
                raise MemoryConflict("工作记忆已被更新，请重新读取后保存")
            return self.read_working(user_id, memory.run_id)

    @staticmethod
    def _record(row) -> MemoryRecord:
        return MemoryRecord(user_id=row["user_id"], content=row["content"], kind=row["kind"],
            source=SourceRef(**json.loads(row["source_json"])), memory_id=row["memory_id"],
            fact_key=row["fact_key"], value=json.loads(row["value_json"]), version_id=row["version_id"],
            version=row["version"], created_at=row["created_at"], updated_at=row["updated_at"], active=bool(row["active"]))

    RECORD_SELECT = """SELECT m.*,v.version_id,v.version,v.content,v.value_json,v.source_json
        FROM memories m JOIN memory_versions v ON v.version_id=m.current_version_id"""

    def get(self, user_id: str, memory_id: str) -> MemoryRecord:
        row = self.connection.execute(self.RECORD_SELECT + " WHERE m.user_id=? AND m.memory_id=?",
                                      (user_id, memory_id)).fetchone()
        if row is None:
            raise MemoryNotFound("记忆不存在或不可访问")
        return self._record(row)

    def _enqueue(self, db, version_id: str, index_name: str, operation: str):
        timestamp = now()
        db.execute("""INSERT OR IGNORE INTO memory_index_jobs
            (version_id,index_name,operation,next_retry_at,created_at,updated_at) VALUES(?,?,?,?,?,?)""",
            (version_id, index_name, operation, timestamp, timestamp, timestamp))
        if operation == "delete":
            # 模型集合切换回来后，同一版本可能再次被索引，旧的删除任务也必须能重新执行。
            db.execute("""UPDATE memory_index_jobs SET status='pending',attempts=0,next_retry_at=?,
                last_error_code=NULL,updated_at=? WHERE version_id=? AND index_name=? AND operation='delete'""",
                (timestamp, timestamp, version_id, index_name))

    def _check_source(self, user_id: str, source: SourceRef) -> None:
        if source.kind == "conversation_message":
            found = self.connection.execute("""SELECT 1 FROM conversation_messages c JOIN sessions s ON s.session_id=c.session_id
                WHERE c.message_id=? AND s.user_id=?""", (source.source_id, user_id)).fetchone()
            if found is None:
                raise MemoryNotFound("来源消息不存在或不可访问")

    def remember(self, record: MemoryRecord, index_name: str, expected_version_id: str | None) -> MemoryRecord:
        content = record.content.strip()
        value = json_text(record.value)
        digest = hashlib.sha256(json_text([content, record.value]).encode()).hexdigest()
        with self.transaction() as db:
            self._check_source(record.user_id, record.source)
            existing = db.execute("SELECT * FROM memories WHERE memory_id=?", (record.memory_id,)).fetchone()
            if existing is not None and existing["user_id"] != record.user_id:
                raise MemoryNotFound("记忆不存在或不可访问")
            if record.fact_key is not None:
                keyed = db.execute("SELECT * FROM memories WHERE user_id=? AND kind=? AND fact_key=?",
                                   (record.user_id, record.kind, record.fact_key)).fetchone()
                if existing and keyed and existing["memory_id"] != keyed["memory_id"]:
                    raise MemoryConflict("事实标识已绑定其他记忆")
                existing = existing or keyed
            elif existing is None:
                existing = db.execute("""SELECT * FROM memories WHERE user_id=? AND kind=?
                    AND fact_key IS NULL AND content_hash=? AND active=1""", (record.user_id, record.kind, digest)).fetchone()
            if existing:
                old = self.get(record.user_id, existing["memory_id"])
                if (old.kind, old.fact_key) != (record.kind, record.fact_key):
                    raise MemoryConflict("同一条记忆不能更换类别或事实标识")
                if expected_version_id is not None and old.version_id != expected_version_id:
                    raise MemoryConflict("长期记忆版本已变化，请重新读取后更新")
                if existing["content_hash"] == digest and old.active:
                    return old
                if expected_version_id is None:
                    raise MemoryConflict("更新已有事实需传入 expected_version_id，避免静默覆盖")
                memory_id, version = old.memory_id, old.version + 1
                for row in db.execute("SELECT version_id FROM memory_versions WHERE memory_id=?", (memory_id,)).fetchall():
                    self._enqueue(db, row[0], index_name, "delete")
            else:
                if expected_version_id is not None:
                    raise MemoryConflict("新记忆不能指定已有版本")
                memory_id, version = record.memory_id, 1
                timestamp = now()
                db.execute("INSERT INTO memories VALUES(?,?,?,?,NULL,1,?,?,?)",
                           (memory_id, record.user_id, record.kind, record.fact_key, digest, timestamp, timestamp))
            version_id, timestamp = str(uuid4()), now()
            db.execute("INSERT INTO memory_versions VALUES(?,?,?,?,?,?,?)",
                       (version_id, memory_id, version, content, value, json_text(asdict(record.source)), timestamp))
            db.execute("UPDATE memories SET current_version_id=?,active=1,content_hash=?,updated_at=? WHERE memory_id=?",
                       (version_id, digest, timestamp, memory_id))
            self._enqueue(db, version_id, index_name, "upsert")
            return self.get(record.user_id, memory_id)

    def forget(self, user_id: str, memory_id: str, index_name: str) -> None:
        with self.transaction() as db:
            self.get(user_id, memory_id)
            db.execute("UPDATE memories SET active=0,updated_at=? WHERE user_id=? AND memory_id=?", (now(), user_id, memory_id))
            # 旧模型集合也可能保留向量，按曾出现过的集合安排删除。
            names = {index_name} | {r[0] for r in db.execute("""SELECT DISTINCT j.index_name FROM memory_index_jobs j
                JOIN memory_versions v ON v.version_id=j.version_id WHERE v.memory_id=?""", (memory_id,))}
            for row in db.execute("SELECT version_id FROM memory_versions WHERE memory_id=?", (memory_id,)).fetchall():
                for name in names:
                    self._enqueue(db, row[0], name, "delete")

    def candidates(self, user_id: str, terms: list[str], kind: str | None,
                   fact_key: str | None, limit: int = 200) -> list[MemoryRecord]:
        clauses, params = ["m.user_id=?", "m.active=1"], [user_id]
        if kind is not None:
            clauses.append("m.kind=?")
            params.append(kind)
        if fact_key is not None:
            clauses.append("m.fact_key=?")
            params.append(fact_key)
        elif terms:
            clauses.append("(" + " OR ".join("instr(lower(v.content),?)>0" for _ in terms) + ")")
            params.extend(terms)
        else:
            return []
        rows = self.connection.execute(self.RECORD_SELECT + " WHERE " + " AND ".join(clauses) +
                                       " ORDER BY m.updated_at DESC,m.memory_id LIMIT ?", (*params, limit))
        return [self._record(row) for row in rows]

    def current_versions(self, user_id: str, version_ids: list[str], kind: str | None,
                         fact_key: str | None) -> dict[str, MemoryRecord]:
        if not version_ids:
            return {}
        placeholders = ",".join("?" for _ in version_ids)
        rows = self.connection.execute(self.RECORD_SELECT + f" WHERE m.user_id=? AND m.active=1 AND v.version_id IN ({placeholders})",
                                      (user_id, *version_ids))
        records = [self._record(row) for row in rows]
        return {r.version_id: r for r in records if (kind is None or r.kind == kind) and (fact_key is None or r.fact_key == fact_key)}

    def version_for_index(self, version_id: str):
        return self.connection.execute("""SELECT v.*,m.user_id,m.kind,m.active,m.current_version_id FROM memory_versions v
            JOIN memories m ON m.memory_id=v.memory_id WHERE v.version_id=?""", (version_id,)).fetchone()

    def index_jobs(self, index_name: str, limit: int):
        return self.connection.execute("""SELECT * FROM memory_index_jobs
            WHERE (index_name=? OR operation='delete') AND status='pending' AND next_retry_at<=? ORDER BY job_id LIMIT ?""",
            (index_name, now(), limit)).fetchall()

    def finish_job(self, job_id: int, *, error_code: str | None = None):
        with self.transaction() as db:
            row = db.execute("SELECT attempts FROM memory_index_jobs WHERE job_id=?", (job_id,)).fetchone()
            attempts = row[0] + 1
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** attempts))).isoformat(timespec="microseconds")
            status = "done" if error_code is None else ("failed" if attempts >= 3 else "pending")
            db.execute("UPDATE memory_index_jobs SET status=?,attempts=?,next_retry_at=?,last_error_code=?,updated_at=? WHERE job_id=?",
                       (status, attempts, retry_at, error_code, now(), job_id))

    def pending_jobs(self, user_id: str | None = None) -> int:
        if user_id is None:
            return self.connection.execute("SELECT COUNT(*) FROM memory_index_jobs WHERE status!='done'").fetchone()[0]
        return self.connection.execute("""SELECT COUNT(*) FROM memory_index_jobs j JOIN memory_versions v ON v.version_id=j.version_id
            JOIN memories m ON m.memory_id=v.memory_id WHERE m.user_id=? AND j.status!='done'""", (user_id,)).fetchone()[0]

    def reindex(self, user_id: str, index_name: str) -> int:
        with self.transaction() as db:
            indexed = db.execute("""SELECT DISTINCT j.version_id,j.index_name,m.active,m.current_version_id
                FROM memory_index_jobs j JOIN memory_versions v ON v.version_id=j.version_id
                JOIN memories m ON m.memory_id=v.memory_id WHERE m.user_id=?""", (user_id,)).fetchall()
            for item in indexed:
                wanted = (item["active"] and item["current_version_id"] == item["version_id"]
                          and item["index_name"] == index_name)
                if wanted:
                    # A→B→A 可能尚未完成 B 的同步，取消对当前集合中有效版本的过期删除。
                    obsolete_operation = "delete"
                else:
                    self._enqueue(db, item["version_id"], item["index_name"], "delete")
                    obsolete_operation = "upsert"
                db.execute("""UPDATE memory_index_jobs SET status='done',last_error_code='INDEX_REPLACED',updated_at=?
                    WHERE version_id=? AND index_name=? AND operation=?""",
                    (now(), item["version_id"], item["index_name"], obsolete_operation))
            records = db.execute("SELECT current_version_id FROM memories WHERE user_id=? AND active=1", (user_id,)).fetchall()
            for row in records:
                self._enqueue(db, row[0], index_name, "upsert")
                db.execute("""UPDATE memory_index_jobs SET status='pending',attempts=0,next_retry_at=?,last_error_code=NULL,updated_at=?
                    WHERE version_id=? AND index_name=? AND operation='upsert'""", (now(), now(), row[0], index_name))
            return len(records)

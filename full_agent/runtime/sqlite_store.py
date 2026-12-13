"""SQLite 持久化检查点和短租约；一个进程只能持有一个任务执行租约。"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import RLock
from uuid import uuid4

from .models import AgentState
from .serialization import state_from_dict, state_to_dict


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_checkpoints (
 run_id TEXT PRIMARY KEY,
 user_id TEXT NOT NULL,
 session_id TEXT NOT NULL,
 status TEXT NOT NULL,
 state_json TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runtime_checkpoint_status
 ON runtime_checkpoints(status,updated_at);
CREATE TABLE IF NOT EXISTS runtime_leases (
 run_id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL,
 expires_at REAL NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runtime_cancel_requests (
 run_id TEXT PRIMARY KEY,
 reason TEXT NOT NULL,
 requested_at TEXT NOT NULL
);
"""


class SQLiteCheckpointStore:
    def __init__(self, path: str | Path, *, max_state_bytes: int = 16 * 1024 * 1024):
        if type(max_state_bytes) is not int or max_state_bytes < 1024:
            raise ValueError("Runtime 状态大小上限必须是不小于 1 KiB 的整数")
        self.path = Path(path)
        self.max_state_bytes = max_state_bytes
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(
            self.path, isolation_level=None, timeout=5, check_same_thread=False
        )
        self.connection.row_factory = sqlite3.Row
        self._lock = RLock()
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.connection.close()
            raise ValueError("不支持的 Runtime 数据库版本")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.executescript(SCHEMA)
        self.connection.execute("PRAGMA user_version=1")

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
                self.connection.execute("COMMIT")
            except BaseException:
                self.connection.execute("ROLLBACK")
                raise

    def _encode(self, state: AgentState) -> str:
        data = state_to_dict(state)
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > self.max_state_bytes:
            raise ValueError("runtime_state_too_large")
        return encoded

    def save(self, state: AgentState) -> None:
        encoded = self._encode(state)
        with self._transaction() as db:
            db.execute("""INSERT INTO runtime_checkpoints
                (run_id,user_id,session_id,status,state_json,updated_at) VALUES(?,?,?,?,?,?)
                ON CONFLICT(run_id) DO UPDATE SET user_id=excluded.user_id,
                session_id=excluded.session_id,status=excluded.status,
                state_json=excluded.state_json,updated_at=excluded.updated_at""",
                (state.context.run_id, state.context.user_id, state.context.session_id,
                 state.status.value, encoded, _now()))

    def save_checked(self, state: AgentState, owner_id: str) -> None:
        """检查租约后保存，避免过期执行者覆盖新执行者的检查点。"""
        encoded = self._encode(state)
        now = datetime.now(timezone.utc).timestamp()
        with self._transaction() as db:
            lease = db.execute(
                "SELECT 1 FROM runtime_leases WHERE run_id=? AND owner_id=? AND expires_at>?",
                (state.context.run_id, owner_id, now),
            ).fetchone()
            if lease is None:
                raise RuntimeError("runtime_lease_lost")
            db.execute("""INSERT INTO runtime_checkpoints
                (run_id,user_id,session_id,status,state_json,updated_at) VALUES(?,?,?,?,?,?)
                ON CONFLICT(run_id) DO UPDATE SET user_id=excluded.user_id,
                session_id=excluded.session_id,status=excluded.status,
                state_json=excluded.state_json,updated_at=excluded.updated_at""",
                (state.context.run_id, state.context.user_id, state.context.session_id,
                 state.status.value, encoded, _now()))

    def load(self, run_id: str) -> AgentState:
        with self._lock:
            row = self.connection.execute(
                "SELECT state_json FROM runtime_checkpoints WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return state_from_dict(json.loads(row["state_json"]))

    def delete(self, run_id: str) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM runtime_checkpoints WHERE run_id=?", (run_id,))
            db.execute("DELETE FROM runtime_leases WHERE run_id=?", (run_id,))

    def list_runs(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("任务列表数量必须在 1～1000 之间")
        with self._lock:
            if status is None:
                rows = self.connection.execute("""SELECT run_id,user_id,session_id,status,updated_at
                    FROM runtime_checkpoints ORDER BY updated_at DESC LIMIT ?""", (limit,))
            else:
                rows = self.connection.execute("""SELECT run_id,user_id,session_id,status,updated_at
                    FROM runtime_checkpoints WHERE status=? ORDER BY updated_at DESC LIMIT ?""",
                    (status, limit))
        return [dict(row) for row in rows]

    def acquire_lease(self, run_id: str, *, ttl_seconds: float = 30,
                      owner_id: str | None = None) -> str | None:
        if not isinstance(run_id, str) or not run_id or ttl_seconds <= 0:
            raise ValueError("租约参数无效")
        owner = owner_id or str(uuid4())
        now = datetime.now(timezone.utc).timestamp()
        with self._transaction() as db:
            db.execute("DELETE FROM runtime_leases WHERE expires_at<=?", (now,))
            try:
                db.execute("INSERT INTO runtime_leases(run_id,owner_id,expires_at,updated_at) VALUES(?,?,?,?)",
                           (run_id, owner, now + ttl_seconds, _now()))
            except sqlite3.IntegrityError:
                return None
        return owner

    def renew_lease(self, run_id: str, owner_id: str, *, ttl_seconds: float = 30) -> bool:
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            result = self.connection.execute("""UPDATE runtime_leases SET expires_at=?,updated_at=?
                WHERE run_id=? AND owner_id=? AND expires_at>?""",
                (now + ttl_seconds, _now(), run_id, owner_id, now))
        return result.rowcount == 1

    def release_lease(self, run_id: str, owner_id: str) -> None:
        with self._lock:
            self.connection.execute("DELETE FROM runtime_leases WHERE run_id=? AND owner_id=?",
                                    (run_id, owner_id))

    def request_cancel(self, run_id: str, reason: str = "cancel_requested") -> None:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("取消任务缺少 run_id")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
            raise ValueError("取消原因必须是 1～200 字符")
        with self._lock:
            self.connection.execute("""INSERT INTO runtime_cancel_requests(run_id,reason,requested_at)
                VALUES(?,?,?) ON CONFLICT(run_id) DO UPDATE SET reason=excluded.reason,
                requested_at=excluded.requested_at""", (run_id, reason.strip(), _now()))

    def is_cancel_requested(self, run_id: str) -> bool:
        with self._lock:
            row = self.connection.execute(
                "SELECT 1 FROM runtime_cancel_requests WHERE run_id=?", (run_id,)
            ).fetchone()
        return row is not None

    def cancel_reason(self, run_id: str) -> str | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT reason FROM runtime_cancel_requests WHERE run_id=?", (run_id,)
            ).fetchone()
        return row["reason"] if row is not None else None

"""团队状态、消息及不可变产物共用事务，Runtime 检查点使用独立数据库。"""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import RLock
from time import time


def encode(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if len(text.encode()) > 2 * 1024 * 1024:
        raise ValueError("团队记录超过 2 MiB 上限")
    return text


class SQLiteTeamStore:
    def __init__(self, path, *, clock=time):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.lock = RLock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.db.close()
            raise ValueError("不支持的 Team 数据库版本")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS teams (
                team_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
                manifest TEXT NOT NULL, policy TEXT NOT NULL, deadline REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'running');
            CREATE TABLE IF NOT EXISTS tasks (
                team_id TEXT NOT NULL REFERENCES teams(team_id), task_id TEXT NOT NULL,
                spec TEXT NOT NULL, run_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending', agent_id TEXT, execution_deadline REAL,
                result TEXT, PRIMARY KEY(team_id, task_id));
            CREATE TABLE IF NOT EXISTS messages (
                message_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, task_id TEXT NOT NULL,
                sender TEXT NOT NULL, recipient TEXT NOT NULL, kind TEXT NOT NULL,
                correlation_id TEXT, payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', attempt INTEGER NOT NULL DEFAULT 0,
                lease_token TEXT, lease_until REAL, created_at REAL NOT NULL,
                FOREIGN KEY(team_id,task_id) REFERENCES tasks(team_id,task_id),
                UNIQUE(team_id,task_id,kind));
            CREATE INDEX IF NOT EXISTS inbox ON messages(recipient,status,created_at);
            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, task_id TEXT NOT NULL,
                content TEXT NOT NULL, sha256 TEXT NOT NULL,
                FOREIGN KEY(team_id,task_id) REFERENCES tasks(team_id,task_id));
            PRAGMA user_version=1;
        """)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def close(self):
        with self.lock:
            self.db.close()

    def team(self, team_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM teams WHERE team_id=?", (team_id,)).fetchone()
        if row is None:
            raise KeyError(team_id)
        return dict(row)

    def tasks(self, team_id):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM tasks WHERE team_id=? ORDER BY rowid", (team_id,))]

    def artifact(self, team_id, artifact_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM artifacts WHERE team_id=? AND artifact_id=?",
                                  (team_id, artifact_id)).fetchone()
        if row is None:
            raise KeyError(artifact_id)
        if hashlib.sha256(row["content"].encode()).hexdigest() != row["sha256"]:
            raise ValueError("产物摘要不匹配")
        return dict(row)

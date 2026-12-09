"""SQLite 是可见版本、归属和引用有效性的唯一权威；FTS 与正文在同一事务写入。"""

import json
from pathlib import Path
import sqlite3
from uuid import uuid4, uuid5, NAMESPACE_URL

from ..core.models import SourceRef
from .errors import EvidenceNotFound, RagError
from .models import Evidence


class SQLiteRagStore:
    def __init__(self, path: Path, identity: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS rag_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS documents(
                document_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,kb_id TEXT NOT NULL,
                path TEXT NOT NULL,title TEXT NOT NULL,current_version TEXT,pending_version TEXT,
                deleted INTEGER NOT NULL DEFAULT 0,UNIQUE(user_id,kb_id,path));
            CREATE TABLE IF NOT EXISTS document_versions(
                version_id TEXT PRIMARY KEY,document_id TEXT NOT NULL REFERENCES documents,
                fingerprint TEXT NOT NULL,status TEXT NOT NULL,title TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS chunks(
                chunk_id TEXT PRIMARY KEY,version_id TEXT NOT NULL REFERENCES document_versions,
                ordinal INTEGER NOT NULL,content TEXT NOT NULL,embedding_text TEXT NOT NULL,
                section TEXT NOT NULL,location TEXT NOT NULL,UNIQUE(version_id,ordinal));
            CREATE INDEX IF NOT EXISTS chunks_version ON chunks(version_id);
            CREATE INDEX IF NOT EXISTS documents_scope ON documents(user_id,kb_id,deleted);
            CREATE TABLE IF NOT EXISTS rag_index_jobs(
                version_id TEXT PRIMARY KEY REFERENCES document_versions,
                status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0);
            CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(chunk_id UNINDEXED,text);
        """)
        prior = self.db.execute("SELECT value FROM rag_meta WHERE key='pipeline'").fetchone()
        if prior and prior[0] != identity:
            self.db.close()
            raise RagError("RAG 模型/切分/分词配置已改变，请使用新存储路径重新导入")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO rag_meta VALUES('pipeline',?)", (identity,))

    def stage(self, user_id, kb_id, path, title, fingerprint, chunks, analyzer):
        document_id = str(uuid5(NAMESPACE_URL, json.dumps([user_id, kb_id, str(path)])))
        existing = self.db.execute("SELECT * FROM documents WHERE document_id=?", (document_id,)).fetchone()
        if existing and not existing['deleted']:
            for field in ('pending_version', 'current_version'):
                version_id = existing[field]
                if not version_id:
                    continue
                version = self.db.execute("SELECT * FROM document_versions WHERE version_id=?", (version_id,)).fetchone()
                if version['fingerprint'] == fingerprint:
                    count = self.db.execute("SELECT count(*) FROM chunks WHERE version_id=?", (version_id,)).fetchone()[0]
                    # 回到当前内容时取消尚未发布的不同版本，防止它稍后覆盖当前内容。
                    if field == 'current_version' and existing['pending_version']:
                        with self.db:
                            self.db.execute("UPDATE documents SET pending_version=NULL WHERE document_id=?", (document_id,))
                            self.db.execute("UPDATE rag_index_jobs SET status='superseded' WHERE version_id=?", (existing['pending_version'],))
                    return document_id, version_id, count, False
        chunks = chunks() if callable(chunks) else chunks
        prepared = [(chunk,analyzer.document(chunk.embedding_text)) for chunk in chunks]
        version_id = str(uuid4())
        with self.db:
            if existing and existing['pending_version']:
                self.db.execute("UPDATE rag_index_jobs SET status='superseded' WHERE version_id=?", (existing['pending_version'],))
            self.db.execute("""INSERT INTO documents(document_id,user_id,kb_id,path,title,pending_version)
                VALUES(?,?,?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET
                title=excluded.title,pending_version=excluded.pending_version,deleted=0""",
                (document_id,user_id,kb_id,str(path),title,version_id))
            self.db.execute("INSERT INTO document_versions(version_id,document_id,fingerprint,status,title) VALUES(?,?,?,'pending',?)",
                (version_id,document_id,fingerprint,title))
            for chunk,lexical_text in prepared:
                chunk_id = str(uuid4())
                self.db.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?)", (chunk_id,version_id,chunk.ordinal,
                    chunk.content,chunk.embedding_text,chunk.section,chunk.location))
                self.db.execute("INSERT INTO chunk_fts VALUES(?,?)", (chunk_id,lexical_text))
            self.db.execute("INSERT INTO rag_index_jobs(version_id) VALUES(?)", (version_id,))
        return document_id, version_id, len(chunks), True

    def jobs(self, user_id, kb_id, limit):
        return self.db.execute("""SELECT j.*,d.document_id FROM rag_index_jobs j
            JOIN document_versions v USING(version_id) JOIN documents d USING(document_id)
            WHERE d.user_id=? AND d.kb_id=? AND d.deleted=0 AND d.pending_version=j.version_id
            AND j.status IN ('pending','failed') AND j.attempts<3 ORDER BY j.rowid LIMIT ?""", (user_id,kb_id,limit)).fetchall()

    def chunks_for_version(self, version_id):
        return self.db.execute("SELECT * FROM chunks WHERE version_id=? ORDER BY ordinal", (version_id,)).fetchall()

    def mark_attempt(self, version_id):
        with self.db:
            self.db.execute("UPDATE rag_index_jobs SET attempts=attempts+1 WHERE version_id=?", (version_id,))

    def publish(self, version_id):
        with self.db:
            updated = self.db.execute("""UPDATE documents SET current_version=?,pending_version=NULL
                WHERE pending_version=? AND deleted=0""", (version_id,version_id)).rowcount
            self.db.execute("UPDATE document_versions SET status=? WHERE version_id=?",
                ('published' if updated else 'superseded',version_id))
            self.db.execute("UPDATE rag_index_jobs SET status=? WHERE version_id=?",
                ('done' if updated else 'superseded',version_id))
        return bool(updated)

    def fail(self, version_id):
        with self.db:
            self.db.execute("UPDATE rag_index_jobs SET status='failed' WHERE version_id=?", (version_id,))
            self.db.execute("UPDATE document_versions SET status='failed' WHERE version_id=?", (version_id,))

    def pending_count(self, user_id, kb_id):
        return self.db.execute("""SELECT count(*) FROM documents
            WHERE user_id=? AND kb_id=? AND deleted=0 AND pending_version IS NOT NULL""", (user_id,kb_id)).fetchone()[0]

    def current_versions(self, user_id, kb_id):
        return [r[0] for r in self.db.execute("""SELECT current_version FROM documents
            WHERE user_id=? AND kb_id=? AND deleted=0 AND current_version IS NOT NULL""", (user_id,kb_id))]

    def status(self, version_id):
        return self.db.execute("SELECT status FROM document_versions WHERE version_id=?", (version_id,)).fetchone()[0]

    def lexical(self, user_id, kb_id, expression, limit):
        if not expression:
            return []
        return [(row[0],row[1]) for row in self.db.execute("""SELECT c.chunk_id,bm25(chunk_fts)
            FROM chunk_fts JOIN chunks c ON c.chunk_id=chunk_fts.chunk_id
            JOIN document_versions v ON v.version_id=c.version_id
            JOIN documents d ON d.document_id=v.document_id
            WHERE chunk_fts MATCH ? AND d.user_id=? AND d.kb_id=? AND d.deleted=0
            AND d.current_version=c.version_id ORDER BY bm25(chunk_fts),c.chunk_id LIMIT ?""",
            (expression,user_id,kb_id,limit))]

    def get_many(self, user_id, kb_id, ids):
        if not ids:
            return {}
        rows = self.db.execute(f"""SELECT c.*,d.document_id,v.title,d.path FROM chunks c
            JOIN document_versions v ON v.version_id=c.version_id
            JOIN documents d ON d.document_id=v.document_id
            WHERE d.user_id=? AND d.kb_id=? AND d.deleted=0 AND d.current_version=c.version_id
            AND c.chunk_id IN ({','.join('?' for _ in ids)})""", (user_id,kb_id,*ids)).fetchall()
        return {r['chunk_id']:Evidence(r['chunk_id'],r['content'],
            SourceRef(r['chunk_id'],'document',r['path']+'#'+r['location']),0.0,
            r['document_id'],r['version_id'],r['title'],r['section'],r['ordinal']) for r in rows}

    def get(self, user_id, kb_id, chunk_id):
        found = self.get_many(user_id,kb_id,[chunk_id]).get(chunk_id)
        if not found:
            raise EvidenceNotFound("证据不存在或已失效")
        return found

    def neighbors(self, user_id, kb_id, chunk_id, radius):
        current = self.get(user_id,kb_id,chunk_id)
        ids = [r[0] for r in self.db.execute("""SELECT chunk_id FROM chunks WHERE version_id=?
            AND ordinal BETWEEN ? AND ? ORDER BY ordinal""", (current.version_id,current.ordinal-radius,current.ordinal+radius))]
        found = self.get_many(user_id,kb_id,ids)
        return [found[key] for key in ids if key in found]

    def remove(self, user_id, kb_id, document_id):
        with self.db:
            changed = self.db.execute("""UPDATE documents SET deleted=1,pending_version=NULL
                WHERE document_id=? AND user_id=? AND kb_id=? AND deleted=0""", (document_id,user_id,kb_id)).rowcount
            if not changed:
                raise EvidenceNotFound("文档不存在或已失效")

    def retry_failed(self, user_id, kb_id):
        with self.db:
            self.db.execute("""UPDATE rag_index_jobs SET attempts=0,status='pending'
                WHERE version_id IN (SELECT pending_version FROM documents
                WHERE user_id=? AND kb_id=? AND deleted=0) AND (status='failed' OR attempts>=3)""", (user_id,kb_id))

    def close(self):
        self.db.close()

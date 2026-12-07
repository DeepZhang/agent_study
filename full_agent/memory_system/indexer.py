"""从持久化任务同步向量；单进程、显式触发，每个任务最多自动尝试三次。"""

from .embedding import EmbeddingClient
from .models import IndexReport
from .sqlite_store import SQLiteMemoryStore
from .vector_store import QdrantMemoryIndex


class MemoryIndexer:
    def __init__(self, store: SQLiteMemoryStore, embedding: EmbeddingClient, index: QdrantMemoryIndex):
        self.store, self.embedding, self.index = store, embedding, index

    def process(self, limit: int = 20) -> IndexReport:
        completed = failed = 0
        for job in self.store.index_jobs(self.embedding.index_name, limit):
            try:
                row = self.store.version_for_index(job["version_id"])
                current = row["active"] and row["current_version_id"] == row["version_id"]
                if job["operation"] == "delete" or not current:
                    self.index.delete(row["version_id"], collection=job["index_name"])
                else:
                    vectors = self.embedding.encode_documents([row["content"]])
                    if len(vectors) != 1:
                        raise ValueError("向量模型未返回一条记录")
                    # 编码期间可能发生更新/遗忘，再检查一次；最终召回还会检查数据库。
                    refreshed = self.store.version_for_index(row["version_id"])
                    if refreshed["active"] and refreshed["current_version_id"] == row["version_id"]:
                        self.index.upsert(row["version_id"], vectors[0], user_id=row["user_id"],
                                          memory_id=row["memory_id"], kind=row["kind"])
                    else:
                        self.index.delete(row["version_id"])
                self.store.finish_job(job["job_id"])
                completed += 1
            except Exception:
                # 不将可能包含原文、路径或第三方异常细节的信息写入任务记录。
                self.store.finish_job(job["job_id"], error_code="INDEX_SYNC_FAILED")
                failed += 1
        return IndexReport(completed, failed, self.store.pending_jobs())

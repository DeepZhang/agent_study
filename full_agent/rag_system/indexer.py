"""持久化索引任务：批量编码、幂等 upsert，全部成功才发布新版本。"""

from .models import IndexReport


class RagIndexer:
    def __init__(self, store, embedding, index, batch_size):
        self.store, self.embedding, self.index, self.batch_size = store, embedding, index, batch_size

    def process(self, user_id, kb_id, limit=10):
        completed = failed = 0
        for job in self.store.jobs(user_id,kb_id,limit):
            version_id = job['version_id']
            self.store.mark_attempt(version_id)
            try:
                if self.index is not None:
                    rows = self.store.chunks_for_version(version_id)
                    for offset in range(0,len(rows),self.batch_size):
                        batch = rows[offset:offset+self.batch_size]
                        vectors = self.embedding.encode_documents([r['embedding_text'] for r in batch])
                        self.index.upsert(batch,vectors,user_id=user_id,kb_id=kb_id)
                completed += self.store.publish(version_id)
            except Exception:
                # 不在日志或错误响应中泄露文档；中断退出后 pending 任务也可重放。
                self.store.fail(version_id)
                failed += 1
        return IndexReport(completed,failed,self.store.pending_count(user_id,kb_id))

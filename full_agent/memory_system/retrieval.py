"""精确/词项候选与向量候选融合，所有向量命中均回 SQLite 检查当前状态。"""

import re

from .models import RecallResult


class MemoryRetriever:
    def __init__(self, store, embedding=None, index=None):
        self.store, self.embedding, self.index = store, embedding, index

    def recall(self, user_id: str, query: str, limit: int, *, kind=None, fact_key=None) -> RecallResult:
        # 中文按字匹配，英文按词匹配；这是基础召回，不等同于语义理解。
        terms = list(dict.fromkeys(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", query.lower())))[:64]
        lexical = self.store.candidates(user_id, terms, kind, fact_key)
        lexical.sort(key=lambda r: sum(term in r.content.lower() for term in terms), reverse=True)
        records, scores = {}, {}

        def merge(items):
            for rank, record in enumerate(items, 1):
                records[record.memory_id] = record
                scores[record.memory_id] = scores.get(record.memory_id, 0) + 1 / (60 + rank)

        merge(lexical)
        warnings = ()
        mode = "exact" if fact_key is not None else "lexical"
        if self.embedding is not None and fact_key is None:
            try:
                hits = self.index.search(user_id, self.embedding.encode_query(query), min(200, max(20, limit * 4)), kind)
                current = self.store.current_versions(user_id, [version_id for version_id, _ in hits], kind, fact_key)
                merge([current[version_id] for version_id, _ in hits if version_id in current])
                mode = "hybrid"
            except Exception:
                warnings = ("SEMANTIC_UNAVAILABLE",)
        if self.store.pending_jobs(user_id):
            warnings += ("INDEX_JOBS_PENDING",)
        ordered = sorted(records, key=lambda key: (-scores[key], key))[:limit]
        return RecallResult([records[key] for key in ordered], mode, warnings)

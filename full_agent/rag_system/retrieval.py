"""双路召回 + RRF；分数仅用于排序，不表示答案正确概率。"""

from collections import Counter, OrderedDict
from dataclasses import replace

from .models import SearchReport


class HybridRetriever:
    def __init__(self, store, analyzer, embedding, index, candidate_limit):
        self.store, self.analyzer, self.embedding, self.index = store, analyzer, embedding, index
        self.candidate_limit = candidate_limit
        # 每个绑定用户/知识库的检索器独立缓存，最多 64 个查询向量；不缓存证据结果。
        self._query_vectors = OrderedDict()

    def _query_vector(self, query):
        key = (self.embedding.index_name,query)
        if key not in self._query_vectors:
            self._query_vectors[key] = self.embedding.encode_query(query)
            if len(self._query_vectors) > 64:
                self._query_vectors.popitem(last=False)
        self._query_vectors.move_to_end(key)
        return self._query_vectors[key]

    def search(self, user_id, kb_id, query, limit):
        if not isinstance(query,str) or not query.strip() or len(query) > 2000:
            raise ValueError("查询须为 1~2000 字符的非空字符串")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("检索数量须为 1~20")
        warnings = []
        n = max(limit,self.candidate_limit)
        rankings = [('lexical', self.store.lexical(user_id,kb_id,self.analyzer.query(query),n))]
        mode = 'lexical'
        if self.index is not None:
            try:
                versions = self.store.current_versions(user_id,kb_id)
                vector_hits = self.index.search(user_id,kb_id,self._query_vector(query),n,versions)
                rankings.append(('vector',vector_hits))
                mode = 'hybrid'
            except Exception:
                warnings.append('语义检索不可用，本次降级为关键词检索')
                mode = 'lexical_fallback'
        if self.store.pending_count(user_id,kb_id):
            warnings.append('知识库存在未发布的索引任务，本次只检索已发布版本')
        scores, methods = Counter(), {}
        for method,hits in rankings:
            for rank,(chunk_id,_) in enumerate(hits,1):
                scores[chunk_id] += 1 / (60 + rank)
                methods.setdefault(chunk_id,[]).append(method)
        # 批量回表，不逐条发 SQL；所有候选都必须通过当前版本与归属检查。
        found = self.store.get_many(user_id,kb_id,list(scores))
        results, contents, per_document = [],set(),Counter()
        for chunk_id in sorted(scores,key=lambda key:(-scores[key],key)):
            item = found.get(chunk_id)
            if item is None:
                continue
            normalized = ''.join(item.content.split())
            if normalized in contents or per_document[item.document_id] >= max(2,(limit+1)//2):
                continue
            contents.add(normalized)
            per_document[item.document_id] += 1
            results.append(replace(item,score=scores[chunk_id],methods=tuple(methods[chunk_id])))
            if len(results) == limit:
                break
        return SearchReport(results,mode,tuple(warnings))

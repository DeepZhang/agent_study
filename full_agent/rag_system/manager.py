"""对外门面：绑定可信用户/知识库；模型只能查询，不能改变作用域。"""

import hashlib
from pathlib import Path

from .errors import EvidenceNotFound
from .loaders import load_document
from .models import EvidenceAssessment, IngestReport


class RagManager:
    def __init__(self, config, user_id, kb_id, store, chunker, analyzer, retriever, indexer, embedding, index):
        self.config, self.user_id, self.kb_id = config,user_id,kb_id
        self.store, self.chunker, self.analyzer = store,chunker,analyzer
        self.retriever, self.indexer, self.embedding, self.index = retriever,indexer,embedding,index

    def ingest(self, path: Path, *, process: bool = True) -> IngestReport:
        path = Path(path).resolve()
        title,blocks,raw = load_document(path,self.config.max_file_bytes)
        fingerprint = hashlib.sha256(raw).hexdigest()
        document_id,version_id,count,updated = self.store.stage(
            self.user_id,self.kb_id,path,title,fingerprint,lambda:self.chunker.split(title,blocks),self.analyzer)
        if process and self.store.status(version_id) != 'published':
            self.process_index_jobs()
        return IngestReport(document_id,count,updated,version_id,self.store.status(version_id))

    def process_index_jobs(self, limit: int = 10):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("每次索引处理数量须为 1~100")
        return self.indexer.process(self.user_id,self.kb_id,limit)

    def retry_failed_jobs(self):
        """修好模型/磁盘问题后，由维护入口显式重置三次失败上限。"""
        self.store.retry_failed(self.user_id,self.kb_id)

    def search(self, query: str, limit: int = 5):
        return self.search_details(query,limit).evidence

    def search_details(self, query: str, limit: int = 5):
        return self.retriever.search(self.user_id,self.kb_id,query,limit)

    def get_chunk(self, chunk_id: str):
        return self.store.get(self.user_id,self.kb_id,chunk_id)

    def get_neighbors(self, chunk_id: str, radius: int = 1):
        if type(radius) is not int or not 0 <= radius <= 2:
            raise ValueError("相邻片段半径须为 0~2")
        return self.store.neighbors(self.user_id,self.kb_id,chunk_id,radius)

    def assess(self, question, evidence):
        if not isinstance(question,str) or not question.strip():
            raise ValueError("待评估问题不能为空")
        gaps = []
        if not evidence:
            gaps.append('没有检索到证据')
        for item in evidence:
            try:
                actual = self.get_chunk(item.chunk_id)
                if (actual.version_id,actual.content,actual.source) != (item.version_id,item.content,item.source):
                    gaps.append('引用内容或版本不匹配')
            except EvidenceNotFound:
                gaps.append('引用已失效或不可访问')
        gaps.append('检索与引用有效性不能证明答案覆盖问题，仍需任务验收检查证据支持程度')
        return EvidenceAssessment(False,list(dict.fromkeys(gaps)),[question] if not evidence else [])

    def remove_document(self, document_id: str):
        self.store.remove(self.user_id,self.kb_id,document_id)

    def close(self):
        try:
            if self.index is not None:
                self.index.close()
        finally:
            self.store.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

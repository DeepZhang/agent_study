"""依赖组装入口，不隐式读配置、下载模型或调用生成 API。"""

import hashlib

from ..config import RagConfig
from ..infrastructure.embedding import LocalEmbeddingClient
from .chunking import CharacterCounter, StructuredChunker
from .indexer import RagIndexer
from .lexical import ChineseLexicalAnalyzer
from .manager import RagManager
from .retrieval import HybridRetriever
from .sqlite_store import SQLiteRagStore
from .vector_store import QdrantRagIndex


def create_rag_service(config: RagConfig | None = None, *, user_id: str, kb_id: str,
                       embedding=None, counter=None) -> RagManager:
    if any(not isinstance(v,str) or not v.strip() or len(v) > 200 for v in (user_id,kb_id)):
        raise ValueError("用户与知识库 ID 须为 1~200 字符的非空字符串")
    config = config if config is not None else RagConfig()
    encoder = (embedding if embedding is not None else LocalEmbeddingClient(config,namespace='rag')) if config.semantic_enabled else None
    token_counter = counter if counter is not None else encoder if encoder is not None else CharacterCounter()
    chunker = StructuredChunker(token_counter,config.chunk_tokens,config.overlap_tokens)
    analyzer = ChineseLexicalAnalyzer()
    identity = '|'.join(('loader-v1',chunker.identity,analyzer.identity,encoder.index_name if encoder else 'lexical-only'))
    store = SQLiteRagStore(config.database_path,identity)
    # 集合名包括切分规则，避免相同模型、不同文档库配置发生向量 ID 混用。
    collection = 'rag_' + hashlib.sha256(identity.encode()).hexdigest()[:20]
    index = QdrantRagIndex(config.vector_path,collection,encoder.dimension) if encoder else None
    retriever = HybridRetriever(store,analyzer,encoder,index,config.candidate_limit)
    indexer = RagIndexer(store,encoder,index,config.batch_size)
    return RagManager(config,user_id,kb_id,store,chunker,analyzer,retriever,indexer,encoder,index)

"""依赖组装入口；不隐式读取根配置，不导入模型依赖或自动下载模型。"""

from ..config import MemoryConfig
from .embedding import EmbeddingClient, LocalEmbeddingClient
from .indexer import MemoryIndexer
from .manager import MemoryManager
from .retrieval import MemoryRetriever
from .sqlite_store import SQLiteMemoryStore
from .vector_store import QdrantMemoryIndex


def create_memory_service(config: MemoryConfig | None = None, *,
                          embedding: EmbeddingClient | None = None) -> MemoryManager:
    config = config if config is not None else MemoryConfig()
    encoder = embedding if embedding is not None else LocalEmbeddingClient(config)
    store = SQLiteMemoryStore(config.database_path)
    index = QdrantMemoryIndex(config.vector_path, encoder.index_name, encoder.dimension) if config.semantic_enabled else None
    retriever = MemoryRetriever(store, encoder if index else None, index)
    indexer = MemoryIndexer(store, encoder, index) if index else None
    return MemoryManager(store, retriever, encoder.index_name, indexer, index)

"""兼容原导入路径；模型基础设施供 memory / RAG 共用。"""

from ..infrastructure.embedding import EmbeddingClient, LocalEmbeddingClient as SharedLocalEmbeddingClient, validate_vector
from .errors import SemanticUnavailable


class LocalEmbeddingClient(SharedLocalEmbeddingClient):
    unavailable_error = SemanticUnavailable

__all__ = ["EmbeddingClient", "LocalEmbeddingClient", "validate_vector"]

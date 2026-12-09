"""本地 BGE 编码，延迟加载；模型版本和编码规则共同决定向量集合身份。"""

import hashlib
import math
from typing import Protocol

import json

from .errors import SemanticUnavailable
from ..config import EmbeddingConfig

def json_text(value):
    # 与最初 memory 实现保持完全相同的指纹序列化，已有集合无需迁移。
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


class EmbeddingClient(Protocol):
    dimension: int
    index_name: str

    def encode_documents(self, texts: list[str]) -> list[list[float]]: ...

    def encode_query(self, query: str) -> list[float]: ...


def validate_vector(vector: list[float], dimension: int) -> list[float]:
    if len(vector) != dimension or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vector):
        raise ValueError("向量维度不匹配或包含无效数字")
    if not any(vector):
        raise ValueError("向量不能全部为零")
    return vector


class LocalEmbeddingClient:
    unavailable_error = SemanticUnavailable

    def __init__(self, config: EmbeddingConfig, *, namespace: str = "memory"):
        self.config = config
        self.dimension = config.dimension
        fingerprint = json_text({"model": config.model_name, "revision": config.model_revision,
                                 "dimension": config.dimension, "query_instruction": config.query_instruction,
                                 "normalize": True, "max_seq_length": 512})
        self.index_name = namespace + "_" + hashlib.sha256(fingerprint.encode()).hexdigest()[:20]
        self._model = None

    @property
    def identity(self) -> str:
        return self.index_name

    def prepare(self, *, allow_download: bool = False) -> None:
        """显式加载/首次下载固定版本的公开模型，不使用 API key。"""
        if self._model is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(self.config.model_name, revision=self.config.model_revision,
                                        cache_folder=str(self.config.model_cache_path), device="cpu",
                                        trust_remote_code=False, token=False,
                                        local_files_only=not allow_download)
            model.max_seq_length = 512
            dimension_reader = getattr(model, "get_embedding_dimension", None)
            actual_dimension = dimension_reader() if dimension_reader else model.get_sentence_embedding_dimension()
            if actual_dimension != self.dimension:
                raise ValueError("配置维度与本地模型不匹配")
            self._model = model
        except Exception as error:
            raise self.unavailable_error("本地向量模型加载失败，请检查依赖、模型缓存和网络") from error

    def count_tokens(self, text: str) -> int:
        self.prepare()
        return len(self._model.tokenizer(text, truncation=False, add_special_tokens=True)["input_ids"])

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        self.prepare()
        try:
            tokens = self._model.tokenizer(texts, truncation=False, add_special_tokens=True)["input_ids"]
            if any(len(ids) > 512 for ids in tokens):
                raise ValueError("向量文本超过 512 token，需先拆分文本")
            result = self._model.encode(texts, normalize_embeddings=True, show_progress_bar=False).tolist()
            return [validate_vector(vector, self.dimension) for vector in result]
        except Exception as error:
            raise self.unavailable_error("本地文本向量生成失败") from error

    def encode_query(self, query: str) -> list[float]:
        return self.encode_documents([self.config.query_instruction + query])[0]

"""Qdrant 本地适配器，只保存向量及关联 ID，不决定记忆是否仍有效。"""

from pathlib import Path

from .embedding import validate_vector


class QdrantMemoryIndex:
    def __init__(self, path: Path, collection: str, dimension: int):
        self.path, self.collection, self.dimension = Path(path), collection, dimension
        self._client = None

    def _open(self):
        if self._client is None:
            from qdrant_client import QdrantClient, models

            self.path.mkdir(parents=True, exist_ok=True)
            client = QdrantClient(path=str(self.path))
            try:
                if not client.collection_exists(self.collection):
                    client.create_collection(self.collection, vectors_config=models.VectorParams(
                        size=self.dimension, distance=models.Distance.COSINE))
                config = client.get_collection(self.collection).config.params.vectors
                if config.size != self.dimension or config.distance != models.Distance.COSINE:
                    raise ValueError("已有向量集合与模型配置不匹配")
            except BaseException:
                client.close()
                raise
            self._client = client
        return self._client

    def upsert(self, version_id: str, vector: list[float], *, user_id: str,
               memory_id: str, kind: str) -> None:
        from qdrant_client import models

        self._open().upsert(collection_name=self.collection, wait=True, points=[models.PointStruct(
            id=version_id, vector=validate_vector(vector, self.dimension),
            payload={"user_id": user_id, "memory_id": memory_id, "version_id": version_id, "kind": kind})])

    def search(self, user_id: str, vector: list[float], limit: int, kind: str | None = None):
        from qdrant_client import models

        conditions = [models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
        if kind is not None:
            conditions.append(models.FieldCondition(key="kind", match=models.MatchValue(value=kind)))
        response = self._open().query_points(collection_name=self.collection,
            query=validate_vector(vector, self.dimension), query_filter=models.Filter(must=conditions),
            limit=limit, with_payload=False)
        return [(str(point.id), point.score) for point in response.points]

    def delete(self, version_id: str, *, collection: str | None = None) -> None:
        from qdrant_client import models

        client = self._open()
        target = collection if collection is not None else self.collection
        if client.collection_exists(target):
            client.delete(collection_name=target, points_selector=models.PointIdsList(points=[version_id]), wait=True)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

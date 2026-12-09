"""RAG 独立本地 Qdrant 目录；过滤知识库，命中后仍须回 SQLite 校验。"""

from pathlib import Path

from ..infrastructure.embedding import validate_vector


class QdrantRagIndex:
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
                settings = client.get_collection(self.collection).config.params.vectors
                if settings.size != self.dimension or settings.distance != models.Distance.COSINE:
                    raise ValueError("RAG 集合维度或距离不匹配")
            except BaseException:
                client.close()
                raise
            self._client = client
        return self._client

    def upsert(self, rows, vectors, *, user_id, kb_id):
        from qdrant_client import models

        if len(rows) != len(vectors):
            raise ValueError("编码数量与片段数量不一致")
        self._open().upsert(collection_name=self.collection, wait=True, points=[models.PointStruct(
            id=row['chunk_id'],vector=validate_vector(vector,self.dimension),
            payload={'user_id':user_id,'kb_id':kb_id,'version_id':row['version_id']})
            for row,vector in zip(rows,vectors)])

    def search(self, user_id, kb_id, vector, limit, versions):
        from qdrant_client import models

        if not versions:
            return []
        response = self._open().query_points(collection_name=self.collection,
            query=validate_vector(vector,self.dimension),limit=limit,with_payload=False,
            query_filter=models.Filter(must=[models.FieldCondition(key=key,match=models.MatchValue(value=value))
                for key,value in (('user_id',user_id),('kb_id',kb_id))] + [models.FieldCondition(
                    key='version_id',match=models.MatchAny(any=versions))]))
        return [(str(point.id),point.score) for point in response.points]

    def close(self):
        if self._client is not None:
            self._client.close()
            self._client = None

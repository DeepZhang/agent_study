"""显式启用后使用真实 BGE tokenizer/CPU 模型 + SQLite + 本地 Qdrant。"""

from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from full_agent.config import RagConfig
from full_agent.infrastructure.embedding import LocalEmbeddingClient
from full_agent.rag_system.errors import EvidenceNotFound
from full_agent.rag_system.factory import create_rag_service


@unittest.skipUnless(os.environ.get('RUN_LOCAL_EMBEDDING_TESTS') == '1','需显式启用真实本地模型集成测试')
class RagEmbeddingIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = LocalEmbeddingClient(RagConfig(),namespace='rag')
        cls.encoder.prepare()

    def test_real_token_budget_semantic_recall_update_restart_and_delete(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = RagConfig(database_path=root/'rag.db',vector_path=root/'vectors')
            path = root/'study.md'
            path.write_text('# 学习时间\n\n每天晚上只有一个小时可以学习课程。\n\n## 养宠物\n\n家里养了一只猫。',encoding='utf-8')
            with create_rag_service(config,user_id='learner',kb_id='notes',embedding=self.encoder) as rag:
                ingested = rag.ingest(path)
                self.assertEqual(ingested.status,'published')
                report = rag.search_details('安排课程时，我有什么时间方面的限制？',3)
                self.assertEqual(report.mode,'hybrid')
                self.assertFalse(report.warnings)
                self.assertIn('一个小时',report.evidence[0].content)
                old_id = report.evidence[0].chunk_id
                chunks = rag.store.chunks_for_version(ingested.version_id)
                self.assertTrue(all(self.encoder.count_tokens(r['embedding_text']) <= 512 for r in chunks))
                path.write_text('# 学习时间\n\n每天晚上可以学习两个小时。',encoding='utf-8')
                latest = rag.ingest(path)
                with self.assertRaises(EvidenceNotFound):
                    rag.get_chunk(old_id)
            with create_rag_service(config,user_id='learner',kb_id='notes',embedding=self.encoder) as rag:
                self.assertEqual(rag.search('学习时间')[0].version_id,latest.version_id)
                rag.remove_document(latest.document_id)
                self.assertFalse(rag.search('学习时间'))

    def test_long_chinese_code_table_and_title_are_not_silently_truncated(self):
        from full_agent.rag_system.chunking import StructuredChunker
        from full_agent.rag_system.models import Block

        chunker = StructuredChunker(self.encoder,360,40)
        blocks = [Block('中文长段落内容。'*200,'章节'*100,'lines=1-1'),
                  Block('```python\n'+'value = 42\n'*200+'```','代码','lines=2-202','code'),
                  Block('|键|说明|\n|---|---|\n'+'|version_id|不可变版本|\n'*100,'表格','lines=203-305','table')]
        chunks = chunker.split('标题'*100,blocks)
        self.assertGreater(len(chunks),10)
        self.assertTrue(all(self.encoder.count_tokens(c.embedding_text) <= 360 for c in chunks))
        vectors = self.encoder.encode_documents([c.embedding_text for c in chunks])
        self.assertEqual(len(vectors),len(chunks))
        self.assertTrue(all(len(v) == 512 for v in vectors))


if __name__ == '__main__':
    unittest.main()

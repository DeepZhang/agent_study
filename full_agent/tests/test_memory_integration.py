"""可选真实模型集成测试：RUN_LOCAL_EMBEDDING_TESTS=1；模型必须已显式下载。"""

from dataclasses import replace
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from full_agent.config import MemoryConfig
from full_agent.core.models import SourceRef
from full_agent.memory_system.embedding import LocalEmbeddingClient
from full_agent.memory_system.factory import create_memory_service
from full_agent.memory_system.models import MemoryRecord


ENABLED = (os.environ.get("RUN_LOCAL_EMBEDDING_TESTS") == "1"
           and importlib.util.find_spec("sentence_transformers") is not None
           and importlib.util.find_spec("qdrant_client") is not None)


@unittest.skipUnless(ENABLED, "显式启用本地模型集成测试并准备模型后运行")
class LocalEmbeddingIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = LocalEmbeddingClient(MemoryConfig())
        cls.encoder.prepare()

    def test_real_cpu_embedding_qdrant_versions_restart_and_forget(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = MemoryConfig(database_path=root / "memory.db", vector_path=root / "vectors")
            with create_memory_service(config, embedding=self.encoder) as memory:
                budget = memory.remember(MemoryRecord("learner", "用户每天晚上只有一个小时可以用来学习。", "preference",
                    SourceRef("confirmed-1", "explicit"), fact_key="learning.daily_minutes", value=60))
                memory.remember(MemoryRecord("learner", "用户养了一只橘色的猫，名字叫小虎。", "fact", SourceRef("confirmed-2", "explicit")))
                memory.remember(MemoryRecord("other", "另一个用户每天可以学习五小时。", "preference", SourceRef("confirmed-3", "explicit")))
                self.assertEqual(memory.process_index_jobs().failed, 0)
                question = "安排课程时，我有什么时间方面的限制？"
                vector = self.encoder.encode_query(question)
                self.assertEqual(len(vector), 512)
                hits = memory.index.search("learner", vector, 3)
                self.assertEqual(hits[0][0], budget.version_id)
                result = memory.recall_details("learner", question)
                self.assertEqual(result.mode, "hybrid")
                self.assertEqual(result.warnings, ())
                self.assertTrue(all(record.user_id == "learner" for record in result.records))
                latest = memory.remember(replace(budget, content="用户每天晚上可以学习两个小时。", value=120),
                                         expected_version_id=budget.version_id)
                # 即便旧向量尚未删除，也不可返回旧版本。
                self.assertNotIn(budget.version_id, [r.version_id for r in memory.recall("learner", question)])
                self.assertEqual(memory.process_index_jobs().failed, 0)
            with create_memory_service(config, embedding=self.encoder) as memory:
                found = memory.recall("learner", question)
                self.assertIn(latest.version_id, [r.version_id for r in found])
                memory.forget("learner", latest.memory_id)
                self.assertNotIn(latest.memory_id, [r.memory_id for r in memory.recall("learner", question)])
                self.assertEqual(memory.process_index_jobs().failed, 0)

    def test_overlong_text_is_not_silently_truncated(self):
        from full_agent.memory_system.errors import SemanticUnavailable
        with self.assertRaises(SemanticUnavailable):
            self.encoder.encode_documents(["中文学习" * 200])


if __name__ == "__main__":
    unittest.main()

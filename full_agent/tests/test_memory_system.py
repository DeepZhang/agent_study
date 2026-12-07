from dataclasses import replace
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from full_agent.config import MemoryConfig, load_memory_config
from full_agent.core.models import SourceRef
from full_agent.memory_system.errors import MemoryConflict, MemoryNotFound
from full_agent.memory_system.factory import create_memory_service
from full_agent.memory_system.models import MemoryRecord


class StubEmbedding:
    """仅用于测试同步和过滤规则，绝不作为语义模型或生产回退。"""
    dimension = 3
    index_name = "test_memory_vectors"

    def encode_documents(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def encode_query(self, query):
        return [1.0, 0.0, 0.0]


class BrokenEmbedding(StubEmbedding):
    def encode_documents(self, texts):
        raise RuntimeError("private original content must not appear in job error")


class MemoryTest(unittest.TestCase):
    semantic = False

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.config = MemoryConfig(database_path=root / "memory.db", vector_path=root / "vectors",
                                   semantic_enabled=self.semantic)
        self.memory = create_memory_service(self.config, embedding=StubEmbedding())
        self.addCleanup(lambda: self.memory.close())
        self.memory.open_session("u1", "s1")
        self.memory.start_run("u1", "s1", "r1")

    def record(self, content="每天学习一小时", **kwargs):
        return MemoryRecord("u1", content, "preference", SourceRef("external-confirmation", "explicit"),
                            fact_key="learning.minutes", value={"minutes": 60}, **kwargs)

    def test_messages_keep_native_items_order_pagination_and_idempotency(self):
        items = [{"role": "user", "content": "计算"},
                 {"type": "function_call", "call_id": "c1", "name": "calculate", "arguments": "{}"},
                 {"type": "function_call_output", "call_id": "c1", "output": '{"result":20}'}]
        for i, item in enumerate(items):
            result = self.memory.append_message("u1", "s1", item, message_id=f"m{i}", run_id="r1")
            self.assertEqual(result.sequence, i + 1)
            self.assertEqual(self.memory.append_message("u1", "s1", item, message_id=f"m{i}", run_id="r1"), result)
        self.assertEqual([m.payload for m in self.memory.get_conversation("u1", "s1")], items)
        self.assertEqual([m.sequence for m in self.memory.get_conversation("u1", "s1", after_sequence=1, limit=1)], [2])
        with self.assertRaises(MemoryConflict):
            self.memory.append_message("u1", "s1", {"content": "changed"}, message_id="m0", run_id="r1")

    def test_sessions_runs_working_and_messages_are_owner_scoped(self):
        self.memory.open_session("u2", "s2")
        for action in (
            lambda: self.memory.open_session("u2", "s1"),
            lambda: self.memory.get_conversation("u2", "s1"),
            lambda: self.memory.read_working("u2", "r1"),
            lambda: self.memory.append_message("u2", "s1", {}),
            lambda: self.memory.start_run("u2", "s2", "r1"),
        ):
            with self.assertRaises(MemoryNotFound):
                action()
        with self.assertRaises(MemoryNotFound):
            self.memory.append_message("u2", "s2", {}, run_id="r1")

    def test_working_memory_revisions_prevent_lost_updates(self):
        first = self.memory.read_working("u1", "r1")
        stale = self.memory.read_working("u1", "r1")
        first.facts["found_entrypoint"] = "main.py"
        first.sources.append(SourceRef("m1", "message"))
        saved = self.memory.save_working("u1", first)
        self.assertEqual(saved.revision, 1)
        self.assertEqual(saved.facts["found_entrypoint"], "main.py")
        with self.assertRaises(MemoryConflict):
            self.memory.save_working("u1", stale)

    def test_long_term_dedup_versions_and_optimistic_update(self):
        first = self.memory.remember(self.record())
        self.assertEqual(self.memory.remember(self.record()).version_id, first.version_id)
        with self.assertRaises(MemoryConflict):
            self.memory.remember(self.record("每天学习两小时"))
        second = self.memory.remember(replace(first, content="每天学习两小时", value={"minutes": 120}),
                                      expected_version_id=first.version_id)
        self.assertEqual(first.memory_id, second.memory_id)
        self.assertNotEqual(first.version_id, second.version_id)
        self.assertEqual(second.version, 2)
        with self.assertRaises(MemoryConflict):
            self.memory.remember(replace(first, content="每天学习三小时"), expected_version_id=first.version_id)
        exact = self.memory.recall_details("u1", "", fact_key="learning.minutes")
        self.assertEqual(exact.mode, "exact")
        self.assertEqual(exact.records, [second])

    def test_long_term_owner_and_source_validation(self):
        first = self.memory.remember(self.record())
        for action in (
            lambda: self.memory.get("u2", first.memory_id),
            lambda: self.memory.forget("u2", first.memory_id),
            lambda: self.memory.remember(replace(first, user_id="u2")),
        ):
            with self.assertRaises(MemoryNotFound):
                action()
        self.assertEqual(self.memory.recall("u2", "学习"), [])
        self.memory.append_message("u1", "s1", {"role": "user", "content": "记住"}, message_id="m1")
        with self.assertRaises(MemoryNotFound):
            self.memory.remember(MemoryRecord("u2", "不可使用其他用户消息", "fact", SourceRef("m1", "conversation_message")))

    def test_forget_is_logical_and_requires_explicit_reactivation(self):
        first = self.memory.remember(self.record())
        self.memory.forget("u1", first.memory_id)
        self.assertFalse(self.memory.get("u1", first.memory_id).active)
        self.assertEqual(self.memory.recall("u1", "学习"), [])
        self.memory.forget("u1", first.memory_id)
        with self.assertRaises(MemoryConflict):
            self.memory.remember(self.record())
        renewed = self.memory.remember(self.record(), expected_version_id=first.version_id)
        self.assertTrue(renewed.active)
        self.assertEqual(renewed.version, 2)

    def test_restart_persists_history_working_and_memory(self):
        self.memory.append_message("u1", "s1", {"role": "user", "content": "hello"})
        working = self.memory.read_working("u1", "r1")
        working.facts["step"] = 2
        self.memory.save_working("u1", working)
        record = self.memory.remember(self.record())
        self.memory.close()
        self.memory = create_memory_service(self.config, embedding=StubEmbedding())
        self.assertEqual(len(self.memory.get_conversation("u1", "s1")), 1)
        self.assertEqual(self.memory.read_working("u1", "r1").facts["step"], 2)
        self.assertEqual(self.memory.get("u1", record.memory_id), record)

    def test_transaction_failure_rolls_back_memory_and_index_job(self):
        self.memory.store.connection.execute("""CREATE TRIGGER reject_index BEFORE INSERT ON memory_index_jobs
            BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(MemoryConflict):
            self.memory.remember(self.record())
        self.assertEqual(self.memory.store.connection.execute("SELECT count(*) FROM memories").fetchone()[0], 0)
        self.assertEqual(self.memory.store.connection.execute("SELECT count(*) FROM memory_versions").fetchone()[0], 0)

    def test_json_limits_and_configuration_validation(self):
        with self.assertRaises(ValueError):
            self.memory.append_message("u1", "s1", {"bad": float("nan")})
        with self.assertRaises(ValueError):
            self.memory.remember(self.record("x" * 2001))
        with self.assertRaises(ValueError):
            self.memory.recall("u1", "学习", limit=0)
        config_file = Path(self.directory.name) / "settings.json"
        config_file.write_text('{"memory":{"database_path":"db.sqlite","semantic_enabled":false}}')
        settings = load_memory_config(config_file)
        self.assertEqual(settings.database_path, config_file.parent / "db.sqlite")
        self.assertFalse(settings.semantic_enabled)
        with self.assertRaises(ValueError):
            MemoryConfig(dimension=True)
        with self.assertRaises(ValueError):
            MemoryConfig(model_revision="main")


@unittest.skipUnless(importlib.util.find_spec("qdrant_client"), "可选向量依赖未安装")
class SemanticMemoryTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.config = MemoryConfig(database_path=root / "memory.db", vector_path=root / "vectors")
        self.memory = create_memory_service(self.config, embedding=StubEmbedding())
        self.addCleanup(lambda: self.memory.close())

    def add(self, user="u1", content="每日学习一小时"):
        return self.memory.remember(MemoryRecord(user, content, "preference", SourceRef("test", "explicit")))

    def test_real_qdrant_filtering_stale_versions_and_forget(self):
        original = self.add()
        self.add("u2", "其他用户的记忆")
        self.assertEqual(self.memory.process_index_jobs().failed, 0)
        result = self.memory.recall_details("u1", "语义候选")
        self.assertEqual(result.mode, "hybrid")
        self.assertEqual([r.memory_id for r in result.records], [original.memory_id])
        updated = self.memory.remember(replace(original, content="每日学习两小时"), expected_version_id=original.version_id)
        # 旧向量还在，但不能返回旧版本；新记录尚未索引，且查询没有字面匹配。
        self.assertEqual(self.memory.recall("u1", "语义候选"), [])
        self.memory.process_index_jobs()
        self.assertEqual(self.memory.recall("u1", "语义候选")[0].version_id, updated.version_id)
        self.memory.forget("u1", updated.memory_id)
        self.assertEqual(self.memory.recall("u1", "语义候选"), [])
        self.assertEqual(self.memory.process_index_jobs().failed, 0)

    def test_failed_indexing_is_persisted_and_has_bounded_retry(self):
        self.memory.indexer.embedding = BrokenEmbedding()
        original = self.add()
        for _ in range(3):
            self.memory.store.connection.execute("UPDATE memory_index_jobs SET next_retry_at='2000'")
            report = self.memory.process_index_jobs()
            self.assertEqual(report.failed, 1)
        job = self.memory.store.connection.execute("SELECT * FROM memory_index_jobs").fetchone()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["attempts"], 3)
        self.assertEqual(job["last_error_code"], "INDEX_SYNC_FAILED")
        self.assertEqual(self.memory.get("u1", original.memory_id).content, original.content)
        self.assertEqual(self.memory.process_index_jobs().failed, 0)
        self.memory.indexer.embedding = StubEmbedding()
        self.memory.reindex("u1")
        self.assertEqual(self.memory.process_index_jobs().completed, 1)

    def test_query_failure_falls_back_and_reopen_keeps_vectors(self):
        original = self.add()
        self.memory.process_index_jobs()
        self.memory.close()
        self.memory = create_memory_service(self.config, embedding=StubEmbedding())
        self.assertEqual(self.memory.recall("u1", "语义候选")[0].memory_id, original.memory_id)
        class BrokenQuery(StubEmbedding):
            def encode_query(self, query):
                raise RuntimeError("private")
        self.memory.retriever.embedding = BrokenQuery()
        result = self.memory.recall_details("u1", "学习")
        self.assertEqual(result.mode, "lexical")
        self.assertIn("SEMANTIC_UNAVAILABLE", result.warnings)
        self.assertEqual(result.records[0].memory_id, original.memory_id)

    def test_model_collection_switch_reindex_and_repeated_delete(self):
        class NewModel(StubEmbedding):
            index_name = "test_memory_vectors_new_model"

        original = self.add()
        self.memory.process_index_jobs()
        self.memory.close()
        self.memory = create_memory_service(self.config, embedding=NewModel())
        self.assertEqual(self.memory.reindex("u1"), 1)
        self.assertEqual(self.memory.process_index_jobs().pending, 0)
        client = self.memory.index._open()
        self.assertEqual(client.count(StubEmbedding.index_name).count, 0)
        self.assertEqual(client.count(NewModel.index_name).count, 1)
        self.memory.close()
        self.memory = create_memory_service(self.config, embedding=StubEmbedding())
        self.memory.reindex("u1")
        self.assertEqual(self.memory.process_index_jobs().pending, 0)
        self.assertEqual(self.memory.index._open().count(StubEmbedding.index_name).count, 1)
        self.memory.forget("u1", original.memory_id)
        self.assertEqual(self.memory.process_index_jobs().pending, 0)
        self.assertEqual(self.memory.index._open().count(StubEmbedding.index_name).count, 0)

    def test_switch_back_before_old_collection_cleanup(self):
        class NewModel(StubEmbedding):
            index_name = "test_memory_vectors_new_model"

        original = self.add()
        self.memory.process_index_jobs()
        self.memory.close()
        self.memory = create_memory_service(self.config, embedding=NewModel())
        self.memory.reindex("u1")
        # 模拟切换后的同步尚未运行，就再次切回原模型。
        self.memory.close()
        self.memory = create_memory_service(self.config, embedding=StubEmbedding())
        self.memory.reindex("u1")
        self.assertEqual(self.memory.process_index_jobs().pending, 0)
        self.assertEqual(self.memory.index._open().count(StubEmbedding.index_name).count, 1)
        self.assertEqual(self.memory.recall("u1", "语义候选")[0].version_id, original.version_id)

    def test_reindex_recovers_failed_deletion_of_forgotten_memory(self):
        from unittest.mock import patch

        original = self.add()
        self.memory.process_index_jobs()
        self.memory.forget("u1", original.memory_id)
        with patch.object(self.memory.index, "delete", side_effect=RuntimeError("offline")):
            for _ in range(3):
                self.memory.store.connection.execute("UPDATE memory_index_jobs SET next_retry_at='2000'")
                self.assertEqual(self.memory.process_index_jobs().failed, 1)
        self.assertEqual(self.memory.recall("u1", "语义候选"), [])
        self.assertEqual(self.memory.reindex("u1"), 0)
        self.assertEqual(self.memory.process_index_jobs().pending, 0)
        self.assertEqual(self.memory.index._open().count(StubEmbedding.index_name).count, 0)


if __name__ == "__main__":
    unittest.main()

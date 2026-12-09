"""RAG 业务测试：真实 SQLite FTS5 / Qdrant；小向量仅隔离模型权重依赖。"""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from full_agent.config import RagConfig, load_rag_config
from full_agent.core.models import ExecutionContext
from full_agent.rag_system.chunking import CharacterCounter, StructuredChunker
from full_agent.rag_system.errors import EvidenceNotFound, RagError
from full_agent.rag_system.factory import create_rag_service
from full_agent.rag_system.loaders import load_document
from full_agent.rag_system.models import Block
from full_agent.rag_system.tool_adapter import register_rag_tools
from full_agent.tool_system.factory import create_readonly_executor
from full_agent.tool_system.models import ToolCall
from full_agent.tool_system.registry import ToolRegistry


class TinyEmbedding(CharacterCounter):
    dimension = 4
    index_name = identity = 'test-topics-v1'

    def __init__(self):
        self.fail = False
        self.batches = []

    def encode_documents(self, texts):
        if self.fail:
            raise RuntimeError('model unavailable')
        self.batches.append(list(texts))
        return [[1.0, float('记忆' in text or 'remember' in text),
                 float('工具' in text or 'function' in text), float('文档' in text)] for text in texts]

    def encode_query(self, text):
        return self.encode_documents([text])[0]


class ChunkingTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_heading_sections_and_original_line_positions(self):
        path = self.root/'notes.md'
        path.write_text('# Agent\n\n## 工具\n\n权限检查。\n\n## 记忆\n\n保存事实。',encoding='utf-8')
        title,blocks,_ = load_document(path,10000)
        chunks = StructuredChunker(CharacterCounter(),100,10).split(title,blocks)
        self.assertTrue(any(c.section == 'Agent / 工具' and 'lines=5-5' in c.location for c in chunks))
        self.assertFalse(any('权限检查' in c.content and '保存事实' in c.content for c in chunks))

    def test_code_fences_do_not_become_headings(self):
        path = self.root/'notes.md'
        path.write_text('# A\n\n```python\n# not a section\nx = 3\n```\n\n下一段',encoding='utf-8')
        _,blocks,_ = load_document(path,10000)
        code = next(b for b in blocks if b.kind == 'code')
        self.assertEqual(code.section,'A')
        self.assertIn('# not a section',code.content)
        chunks = StructuredChunker(CharacterCounter(),100,10).split('notes',blocks)
        self.assertTrue(any(c.content == code.content for c in chunks))

    def test_long_paragraph_budget_overlap_and_no_character_loss(self):
        text = ''.join(f'第{i}句说明切分预算。' for i in range(70))
        chunks = StructuredChunker(CharacterCounter(),100,10).split('标题',[Block(text,'章节','lines=1-1')])
        self.assertGreater(len(chunks),5)
        self.assertTrue(all(len(c.embedding_text)+2 <= 100 for c in chunks))
        for chunk in chunks:
            self.assertIn(chunk.content,text)
        positions = [tuple(map(int,c.location.split('chars=')[1].split('-'))) for c in chunks]
        self.assertEqual((positions[0][0],positions[-1][1]),(0,len(text)))
        self.assertTrue(all(a[1] >= b[0] for a,b in zip(positions,positions[1:])))

    def test_long_titles_cannot_exceed_budget(self):
        chunks = StructuredChunker(CharacterCounter(),64,0).split('标题'*300,[Block('正文'*100,'章节'*100,'lines=1-1')])
        self.assertTrue(all(len(c.embedding_text)+2 <= 64 for c in chunks))
        self.assertTrue(all(c.section == '章节'*100 for c in chunks))

    def test_oversized_code_preserves_all_characters_without_overlap(self):
        text = '```python\n'+'a = 1\n'*100+'```'
        chunks = StructuredChunker(CharacterCounter(),100,10).split('code',[Block(text,'','lines=1-102','code')])
        self.assertEqual(''.join(c.content for c in chunks),text)

    def test_empty_unsupported_binary_and_size_limits(self):
        for name,content in [('a.md',b''),('a.docx',b'fake'),('a.txt',b'\0')]:
            path = self.root/name
            path.write_bytes(content)
            with self.assertRaises(RagError):
                load_document(path,100)
        path = self.root/'big.txt'
        path.write_bytes(b'a'*101)
        with self.assertRaises(RagError):
            load_document(path,100)

    def test_text_pdf_page_provenance_and_image_pdf_failure(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=300,height=300)
        font = DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),
                                 NameObject('/BaseFont'):NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 10 10 Td (SQLite stores records.) Tj ET')
        page[NameObject('/Contents')] = stream
        path = self.root/'text.pdf'
        writer.write(path)
        _,blocks,_ = load_document(path,10000)
        self.assertEqual(blocks[0].location,'page=1')
        self.assertIn('SQLite',blocks[0].content)
        writer = PdfWriter()
        writer.add_blank_page(width=300,height=300)
        writer.write(path)
        with self.assertRaises(RagError):
            load_document(path,10000)


class RagSystemTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = RagConfig(database_path=self.root/'rag.db',vector_path=self.root/'vectors',semantic_enabled=False)
        self.rag = self.open()

    def open(self, user='alice', kb='notes', config=None, embedding=None):
        manager = create_rag_service(config or self.config,user_id=user,kb_id=kb,embedding=embedding)
        self.addCleanup(manager.close)
        return manager

    def document(self, name='memory.md', content='# 记忆\n\nSQLite 保存记忆原文及当前版本。'):
        path = self.root/name
        path.write_text(content,encoding='utf-8')
        return path

    def test_chinese_keywords_exact_symbol_provenance_and_no_raw_match_injection(self):
        report = self.rag.ingest(self.document(content='# 权限\n\nToolPolicy 通过 allowed_permissions 检查工具权限。'))
        for query in ('工具权限','ToolPolicy','allowed_permissions','" OR *'):
            results = self.rag.search(query)
            if query != '" OR *':
                self.assertTrue(results,query)
                self.assertEqual(results[0].document_id,report.document_id)
                self.assertIn('#lines=',results[0].source.location)
                self.assertEqual(results[0].trust_level,'external')

    def test_unchanged_ingest_skips_splitting_and_embedding(self):
        path = self.document()
        first = self.rag.ingest(path)
        with patch.object(self.rag.chunker,'split',side_effect=AssertionError('must not re-chunk')):
            second = self.rag.ingest(path)
        self.assertFalse(second.updated)
        self.assertEqual(first.version_id,second.version_id)

    def test_pending_version_not_visible_and_atomic_publish(self):
        path = self.document()
        first = self.rag.ingest(path)
        old_id = self.rag.search('SQLite')[0].chunk_id
        path.write_text('# 更新\n\nPostgreSQL 保存文档。',encoding='utf-8')
        second = self.rag.ingest(path,process=False)
        self.assertNotEqual(first.version_id,second.version_id)
        self.assertEqual(self.rag.get_chunk(old_id).version_id,first.version_id)
        self.assertFalse(self.rag.search('PostgreSQL'))
        self.assertTrue(self.rag.search_details('SQLite').warnings)
        self.assertEqual(self.rag.process_index_jobs().completed,1)
        self.assertTrue(self.rag.search('PostgreSQL'))
        self.assertFalse(self.rag.search('SQLite'))
        with self.assertRaises(EvidenceNotFound):
            self.rag.get_chunk(old_id)

    def test_revert_to_published_content_cancels_pending(self):
        path = self.document()
        original = path.read_text()
        first = self.rag.ingest(path)
        path.write_text('# 更新\n\nMySQL',encoding='utf-8')
        self.rag.ingest(path,process=False)
        path.write_text(original,encoding='utf-8')
        reverted = self.rag.ingest(path)
        self.assertEqual(reverted.version_id,first.version_id)
        self.assertEqual(self.rag.process_index_jobs().completed,0)
        self.assertTrue(self.rag.search('SQLite'))

    def test_delete_invalidates_hits_pending_jobs_and_direct_ids(self):
        path = self.document()
        first = self.rag.ingest(path)
        chunk = self.rag.search('SQLite')[0]
        path.write_text('# 更新\n\n新版 SQLite',encoding='utf-8')
        self.rag.ingest(path,process=False)
        self.rag.remove_document(first.document_id)
        self.assertEqual(self.rag.process_index_jobs().completed,0)
        self.assertFalse(self.rag.search('SQLite'))
        with self.assertRaises(EvidenceNotFound):
            self.rag.get_chunk(chunk.chunk_id)
        again = self.rag.ingest(path)
        self.assertEqual(first.document_id,again.document_id)
        self.assertNotEqual(first.version_id,again.version_id)

    def test_user_and_knowledge_base_isolation(self):
        item = self.rag.ingest(self.document())
        evidence = self.rag.search('SQLite')[0]
        for other in (self.open('bob'),self.open(kb='private')):
            self.assertFalse(other.search('SQLite'))
            with self.assertRaises(EvidenceNotFound):
                other.get_chunk(evidence.chunk_id)
            with self.assertRaises(EvidenceNotFound):
                other.remove_document(item.document_id)

    def test_neighbors_bounded_to_same_current_document(self):
        self.rag.ingest(self.document(content='# A\n\n'+'SQLite 记忆。'*200))
        item = self.rag.search('SQLite')[0]
        neighbors = self.rag.get_neighbors(item.chunk_id,2)
        self.assertLessEqual(len(neighbors),5)
        self.assertTrue(all(e.version_id == item.version_id for e in neighbors))
        with self.assertRaises(ValueError):
            self.rag.get_neighbors(item.chunk_id,3)

    def test_assessment_does_not_claim_answer_support_and_checks_tampering(self):
        self.rag.ingest(self.document())
        evidence = self.rag.search('SQLite')
        self.assertFalse(self.rag.assess('原文在哪里？',evidence).sufficient)
        evidence[0] = replace(evidence[0],content='forged')
        self.assertIn('引用内容或版本不匹配',self.rag.assess('原文在哪里？',evidence).gaps)

    def test_restart_retains_published_fts_index(self):
        self.rag.ingest(self.document())
        reopened = self.open()
        self.assertTrue(reopened.search('SQLite'))

    def test_configuration_change_rejected_without_silently_mixing_indices(self):
        with self.assertRaises(RagError):
            self.open(config=replace(self.config,chunk_tokens=128))

    def test_scope_query_limit_validation(self):
        for user in ('',None,'a'*201):
            with self.assertRaises(ValueError):
                self.open(user=user)
        for query,limit in (('',5),('x'*2001,5),('sqlite',0),('sqlite',True)):
            with self.assertRaises(ValueError):
                self.rag.search(query,limit)

    def test_readonly_tools_bind_identity_and_use_executor(self):
        self.rag.ingest(self.document())
        registry = ToolRegistry()
        register_rag_tools(registry,self.rag)
        tools = create_readonly_executor(registry)
        ctx = ExecutionContext('alice','session','run')
        result = tools.execute(ToolCall('1','search_knowledge','{"query":"SQLite"}'),ctx)
        self.assertTrue(result.success)
        chunk_id = result.data['evidence'][0]['chunk_id']
        read = tools.execute(ToolCall('2','get_knowledge_chunk',json.dumps({'chunk_id':chunk_id})),ctx)
        self.assertTrue(read.success)
        bad = tools.execute(ToolCall('3','search_knowledge','{"query":"SQLite","user_id":"bob"}'),ctx)
        self.assertFalse(bad.success)
        missing = tools.execute(ToolCall('4','get_knowledge_chunk','{"chunk_id":"missing"}'),ctx)
        self.assertEqual(missing.error_code,'EVIDENCE_NOT_FOUND')

    def test_config_load_defaults_relative_paths_and_invalid_options(self):
        path = self.root/'config.json'
        path.write_text('{"rag":{"database_path":"data/rag.db","semantic_enabled":false}}')
        config = load_rag_config(path)
        self.assertEqual(config.database_path,self.root/'data/rag.db')
        self.assertFalse(config.semantic_enabled)
        for values in ({'chunk_tokens':513},{'overlap_tokens':200},{'candidate_limit':0},{'semantic_enabled':1}):
            with self.assertRaises(ValueError):
                RagConfig(**values)
        path.write_text('{"rag":{"unknown":1}}')
        with self.assertRaises(ValueError):
            load_rag_config(path)


class HybridIndexTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.encoder = TinyEmbedding()
        self.config = RagConfig(database_path=self.root/'rag.db',vector_path=self.root/'vectors')
        self.rag = create_rag_service(self.config,user_id='alice',kb_id='notes',embedding=self.encoder)
        self.addCleanup(self.rag.close)
        self.path = self.root/'memory.md'
        self.path.write_text('# 记忆\n\nSQLite 保存记忆原文。',encoding='utf-8')

    def test_true_hybrid_rrf_joins_by_id_and_version_filter_prevents_stale_starvation(self):
        old = self.rag.ingest(self.path)
        for i in range(5):
            self.path.write_text(f'# 记忆\n\nSQLite 保存最新记忆原文，版本 {i}。',encoding='utf-8')
            new = self.rag.ingest(self.path)
        report = self.rag.search_details('记忆')
        self.assertEqual(report.mode,'hybrid')
        self.assertEqual(report.warnings,())
        self.assertTrue(all(e.version_id == new.version_id for e in report.evidence))
        self.assertNotEqual(old.version_id,new.version_id)
        self.assertEqual(report.evidence[0].methods,('lexical','vector'))

    def test_query_vector_cache_avoids_reencoding_but_rechecks_live_versions(self):
        first = self.rag.ingest(self.path)
        self.rag.search('记忆')
        count = len(self.encoder.batches)
        self.rag.search('记忆')
        self.assertEqual(len(self.encoder.batches),count)
        self.rag.remove_document(first.document_id)
        self.assertFalse(self.rag.search('记忆'))

    def test_qdrant_filters_user_and_kb_before_returning_candidates(self):
        self.rag.ingest(self.path)
        # 共用当前连接模拟另一知识库的向量，避免同一路径双客户端锁冲突。
        from uuid import uuid4
        foreign = {'chunk_id':str(uuid4()),'version_id':str(uuid4())}
        self.rag.index.upsert([foreign],[[1,1,0,0]],user_id='bob',kb_id='private')
        versions = self.rag.store.current_versions('alice','notes') + [foreign['version_id']]
        hits = self.rag.index.search('alice','notes',[1,1,0,0],20,versions)
        self.assertNotIn(foreign['chunk_id'],[key for key,_ in hits])

    def test_shared_encoder_preserves_existing_memory_collection_identity(self):
        import hashlib
        from full_agent.config import MemoryConfig
        from full_agent.memory_system.embedding import LocalEmbeddingClient
        from full_agent.memory_system.sqlite_store import json_text
        config = MemoryConfig()
        fingerprint = json_text({'model':config.model_name,'revision':config.model_revision,'dimension':config.dimension,
            'query_instruction':config.query_instruction,'normalize':True,'max_seq_length':512})
        self.assertEqual(LocalEmbeddingClient(config).index_name,'memory_'+hashlib.sha256(fingerprint.encode()).hexdigest()[:20])

    def test_semantic_failure_retains_old_version_until_success_and_retry_is_durable(self):
        old = self.rag.ingest(self.path)
        self.encoder.fail = True
        self.path.write_text('# 新版\n\nQdrant 保存向量。',encoding='utf-8')
        pending = self.rag.ingest(self.path)
        self.assertEqual(pending.status,'failed')
        fallback = self.rag.search_details('SQLite')
        self.assertEqual(fallback.mode,'lexical_fallback')
        self.assertEqual(fallback.evidence[0].version_id,old.version_id)
        self.assertFalse(self.rag.search('Qdrant'))
        self.rag.process_index_jobs()
        self.rag.process_index_jobs()
        self.assertEqual(self.rag.process_index_jobs().failed,0)
        self.encoder.fail = False
        self.rag.retry_failed_jobs()
        self.assertEqual(self.rag.process_index_jobs().completed,1)
        self.assertEqual(self.rag.search('Qdrant')[0].version_id,pending.version_id)

    def test_partial_upsert_failure_replays_same_ids(self):
        self.config = replace(self.config,batch_size=1,chunk_tokens=64,overlap_tokens=0)
        self.rag.close()
        # 新路径因 pipeline 配置已改变。
        self.config = replace(self.config,database_path=self.root/'batch.db',vector_path=self.root/'batch-vectors')
        self.rag = create_rag_service(self.config,user_id='alice',kb_id='notes',embedding=self.encoder)
        self.addCleanup(self.rag.close)
        self.path.write_text('# 记忆\n\n'+'SQLite 记忆原文。'*80,encoding='utf-8')
        original = self.rag.index.upsert
        calls = []
        def fail_second(rows,vectors,**scope):
            calls.append(rows[0]['chunk_id'])
            if len(calls) == 2:
                raise RuntimeError('disk unavailable')
            return original(rows,vectors,**scope)
        with patch.object(self.rag.index,'upsert',side_effect=fail_second):
            pending = self.rag.ingest(self.path)
        self.assertEqual(pending.status,'failed')
        self.assertFalse(self.rag.search('SQLite'))
        self.assertEqual(self.rag.process_index_jobs().completed,1)
        self.assertTrue(self.rag.search('SQLite'))
        points = self.rag.index._open().count(self.rag.index.collection,exact=True).count
        self.assertEqual(points,pending.chunk_count)

    def test_pending_jobs_survive_close_and_reopen(self):
        report = self.rag.ingest(self.path,process=False)
        self.rag.close()
        self.rag = create_rag_service(self.config,user_id='alice',kb_id='notes',embedding=self.encoder)
        self.addCleanup(self.rag.close)
        self.assertEqual(self.rag.process_index_jobs().completed,1)
        self.assertEqual(self.rag.search('记忆')[0].version_id,report.version_id)

    def test_sqlite_rejects_foreign_vector_candidates_even_if_backend_misbehaves(self):
        self.rag.ingest(self.path)
        with patch.object(self.rag.index,'search',return_value=[('untrusted-id',1.0)]):
            self.assertFalse(self.rag.search('unrelated English query'))

    def test_runtime_responses_tool_loop_executes_rag_and_returns_evidence(self):
        from full_agent.llm.client import ModelResponse
        from full_agent.planning_system.models import Plan, PlanStep, TaskSpec
        from full_agent.runtime.control import RunControl
        from full_agent.runtime.execution import ModelStepExecutor
        from full_agent.runtime.models import AgentState, RunLimits

        self.rag.ingest(self.path)
        registry = ToolRegistry()
        register_rag_tools(registry,self.rag)
        tools = create_readonly_executor(registry)
        class Model:
            def __init__(self):
                self.requests = []
            def respond(self,request):
                self.requests.append(json.loads(json.dumps(request)))
                if len(self.requests) == 1:
                    return ModelResponse('completed',[{'type':'function_call','call_id':'rag-call',
                        'name':'search_knowledge','arguments':'{"query":"记忆"}'}])
                return ModelResponse('completed',text=json.dumps({'action':'verify','content':'SQLite 保存原文',
                    'reason':'','invalidated_step_ids':[]}))
        model = Model()
        task = TaskSpec('查找原文存储位置',('source_valid',))
        step = PlanStep('lookup','检索资料',['source_valid'],required_tools=['search_knowledge'])
        state = AgentState(ExecutionContext('alice','session','run'),task)
        result = ModelStepExecutor(model,tools).execute(task,Plan(task.goal,steps=[step]),step,{},phase='build',
            feedback=None,previous_attempt=None,context=state.context,control=RunControl(state,RunLimits()))
        self.assertTrue(result.tool_results[0].result.success)
        output = model.requests[1]['input'][-1]
        self.assertEqual(output['call_id'],'rag-call')
        self.assertIn('SQLite',output['output'])
        self.assertEqual(state.tool_call_count,1)


if __name__ == '__main__':
    unittest.main()

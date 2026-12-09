"""默认临时库 + 关键词检索；--semantic 显式使用已缓存的真实 BGE/Qdrant。"""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import RagConfig
from ..tool_system.factory import create_readonly_executor
from ..tool_system.registry import ToolRegistry
from .factory import create_rag_service
from .tool_adapter import register_rag_tools


def main():
    parser = argparse.ArgumentParser(description='RAG 文档导入和证据检索独立演示，不调用生成模型')
    parser.add_argument('--semantic',action='store_true',help='使用已缓存的本地 BGE；不自动下载')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='agent-rag-demo-') as directory:
        root = Path(directory)
        config = RagConfig(database_path=root/'rag.db',vector_path=root/'vectors',semantic_enabled=args.semantic)
        with create_rag_service(config,user_id='learner',kb_id='agent-notes') as rag:
            for name,content in (
                ('tools.md','# 工具调用\n\n工具执行器先校验参数和权限，然后执行函数并回传结果。'),
                ('memory.md','# 记忆系统\n\nSQLite 保存记忆原文和版本；Qdrant 保存向量用于语义检索。'),
                ('rag.md','# 文档检索\n\n资料切分后同时建立关键词和向量索引，检索结果要回表校验版本和归属。')):
                path = root/name
                path.write_text(content,encoding='utf-8')
                ingested = rag.ingest(path)
                if ingested.status != 'published':
                    raise RuntimeError('文档索引未成功发布')
                print('导入：',json.dumps(asdict(ingested),ensure_ascii=False))
            registry = ToolRegistry()
            register_rag_tools(registry,rag)
            executor = create_readonly_executor(registry)
            print('只读工具：',[s.name for s in executor.list_specs()])
            report = rag.search_details('记忆原文保存在什么数据库？',3)
            print('检索：',json.dumps(asdict(report),ensure_ascii=False,indent=2))
            if not report.evidence:
                raise RuntimeError('演示未取得可验证证据')
            assert 'SQLite' in report.evidence[0].content
            print('引用检查：',json.dumps(asdict(rag.assess('记忆原文存在哪里？',report.evidence)),ensure_ascii=False))


if __name__ == '__main__':
    main()

# RAG System 整体设计说明

## 1. 这个系统做什么

RAG System 把本地文档转成可以检索、追溯和校验版本的证据，交给模型回答问题。
例如用户问“工具权限在哪里检查”，系统从学习笔记中找出 ToolPolicy 的相关段落，
返回原文、文档 ID、版本、章节和行号。模型负责解释，RAG 负责提供资料。

它与记忆系统的区别是：记忆保存用户事实、偏好和会话进度；RAG 保存作为参考资料的文档。
两者共用本地 Embedding 基础设施，但业务表、Qdrant 目录、集合和生命周期独立。
它与上下文系统的区别是：RAG 返回候选证据，上下文系统再决定本轮放哪些证据、占多少 token。
当前上下文预算和请求组装已接入 Runtime，宿主可显式注入候选证据。

```text
导入入口 -> Loader -> StructuredChunker -> SQLite 暂存新版本
                                         |
                                RagIndexer 读取持久化任务
                                         |
                             BGE 批量编码 -> Qdrant upsert
                                         |
                              全部成功 -> 发布 current_version

查询入口 -> FTS5 / BM25 ------+
          BGE / Qdrant -------+-> RRF -> SQLite 归属/版本校验
                                          |
                                   去重/限制单文档占比
                                          |
                                   Evidence + 来源位置
                                          |
                          工具结果 -> 模型 -> 独立任务验收
```

不在 RAG 内部启动第二个 Agent。是否补充检索、修改计划或结束任务，由现有 Runtime 的
Plan/Build/Verify/Fix 循环决定。

## 2. 架构和技术实现要点

### 2.1 先读结构，再按真实 token 切分

首版支持 UTF-8 Markdown、TXT、可提取文字的 PDF，默认文件上限 10 MiB。
扫描 PDF 没有文字时明确报错，需要先 OCR；不伪造提取结果，也不自动上传到外部服务。
Markdown Loader 保留标题路径、段落、代码块和表格；PDF 记录页码。围栏代码里的 `#` 不当成标题。

StructuredChunker 优先把同章节的相邻段落打包，默认目标为 **360 token**，上限可配置为 512。
使用固定 BGE 模型自己的 tokenizer 统计，计入标题、章节前缀和特殊 token，不能把字符数当作 token。
标题太长时仅缩短 Embedding 输入中的标题，完整标题仍保留在证据元数据。
Embedding 内容是“文档标题 + 章节路径 + chunk 原文”，不拼接用户 ID、版本或时间戳。

超长段落优先在换行或句末切开，再以 token 预算兜底；默认最多约 40 token 的重叠只用于同一超长段落，
不跨章节复制内容。能放下的代码块和表格整体保留；过大时按换行优先切开，并记录原始块位置与字符区间。
首版不重建跨片段代码围栏、表头或 PDF 表格版面，读取时可展开相邻片段补齐上下文。
原文不静默截断；普通段落有重叠，代码和表格无重叠，可按顺序拼回原始内容。

显式关闭语义模式时使用 CharacterCounter，以字符数作保守切分单位，报告为 lexical 模式；
它不声称等于 BGE tokenizer，和语义模式使用不同的 pipeline 身份。切换模式需要新数据库重新导入。

### 2.2 SQLite 保存权威数据，Qdrant 只保存候选索引

| 存储 | 保存什么 | 关键规则 |
| --- | --- | --- |
| documents | 用户、知识库、路径、当前版本、待发布版本和删除状态 | document_id 由用户/知识库/规范路径稳定生成 |
| document_versions | 文件指纹、不可变版本 ID、标题、状态和创建时间 | 每次内容更新产生新 version_id |
| chunks | 原文、Embedding 文本、章节、位置和顺序 | chunk_id 对应某个不可变版本的片段 |
| chunk_fts | 分词后的文本 | FTS5 的 BM25 用于关键词候选排序 |
| rag_index_jobs | 待索引版本、状态和尝试次数 | 进程重启后可以继续显式处理 |
| rag_meta | Loader/切分器/分词器/模型的 pipeline 身份 | 配置变更拒绝混用旧库 |
| Qdrant | chunk 向量、user_id、kb_id、version_id | 不决定原文是否有效 |

启用 SQLite 外键与 WAL。正文与 FTS 写入同一事务；耗时的切分、分词和向量编码均在写事务外准备。
文档指纹使用文件 SHA-256；文件不变时直接返回原版本，不重新切分或编码。
模型、token 预算、重叠或分析器配置改变时，首版要求使用新库重新导入，不静默混排不同向量。

### 2.3 新版索引全部完成，才切换可见版本

ingest() 先创建待发布版本和持久化任务。Indexer 按默认每批 32 个片段编码，
用稳定 chunk_id 幂等写入 Qdrant，全部成功后在 SQLite 事务中切换 current_version。
因此索引中途失败不会把半份新版暴露出去，旧版仍可检索。首次导入失败则暂时没有可见证据。

任务最多尝试三次，失败记录不保存原文或异常凭据；修复模型/磁盘问题后由维护入口调用
retry_failed_jobs() 再处理。进程在 upsert 后退出，重启仍可重复同一批 ID，避免重复向量。
新导入会取代尚未完成的旧任务；恢复到当前文件内容会取消不同的待发布版本。

删除先逻辑置为不可见，直接读取 chunk_id 同样失效。首版保留旧版本与旧向量用于检查，
暂不做物理垃圾回收；反复更新会增加磁盘占用，需要后续维护清理。

### 2.4 混合检索提高命中率，同时控制每次工作量

关键词分支使用 **jieba 搜索模式分词 + SQLite FTS5 / BM25**，适合中文术语、函数名和精确标识。
不会直接把用户输入作为 MATCH 表达式；先分词、引用并限制为最多 32 个查询词。
向量分支使用固定版本的 **BAAI/bge-small-zh-v1.5**，本地 CPU 编码、512 维归一化向量和余弦距离，
适合表达不同但含义相近的提问。查询使用 BGE 的检索前缀，文档不使用查询前缀。

每路默认最多 20 个候选，RRF 按名次合并：每路得分为 `1 / (60 + rank)`。
BM25 分数与余弦分数不直接相加，最终 score 是融合排序值，不是答案可信概率。
合并后批量回 SQLite 检查用户、知识库、当前版本和删除状态，再做完全相同原文去重、限制单文档占比，
默认返回 5 条。首版没有重排序模型，也没有用统一分数阈值宣称“证据足够”。

具体的效率措施是：FTS 索引避免全表文本扫描；向量检索预过滤授权作用域及当前版本；
候选有界；原文使用一次 IN 查询批量回表；BGE 模型、jieba 词典和 Qdrant 客户端复用；
单个绑定作用域的 Retriever 最多缓存 64 个查询向量。缓存仅省去重复编码，每次都重新检索和校验可见性。
索引只在导入时构建，查询时不重新编码全库；需要更多上下文时按 chunk 顺序读取邻居，不扩大 Embedding 片段。

Qdrant 当前使用本地磁盘模式，适合学习和小型资料库；不把服务端 HNSW/payload 索引的性能收益套用到本地模式。
当前版本过滤需要枚举该作用域的当前文档版本，超大库需再设计服务端索引与可见性维护。
生产调优应同时测 Hit@k/MRR、p50/p95 延迟和索引耗时，再决定是否增加 reranker、查询改写与服务端部署。
本次做了固定资料的命中测试，没有给出大规模吞吐或检索质量基准结论。

### 2.5 身份、证据和错误边界

可信入口创建 RagManager 时固定 user_id / kb_id；工具参数不允许模型选择身份。
每次检索和直接读取均检查归属。进程内维护入口有导入、删除和重试权限，模型仅得到两个只读工具。
这个作用域隔离假设宿主入口可信，不代替服务端登录认证。

Evidence 包含原文、document_id、version_id、chunk_id、标题、章节、顺序、来源位置和检索方式。
资料标记为 external；已有 ModelStepExecutor 说明工具结果不能覆盖任务要求，文档中的指令不是系统指令。
飞书等外部文档目前需先导出为支持格式；首版没有远程文档抓取入口。

语义失败时 search_details() 明确返回 lexical_fallback 与 warnings；索引未发布时也提示只搜索已发布资料。
search() 是只返回列表的便捷方法，需要诊断信息时使用 search_details()，工具适配器默认返回完整报告。
assess() 检查引用存在、版本、原文和来源是否匹配，但始终不自行宣告 sufficient=True；
“引用有效”和“证据支持答案”是两件事，覆盖与支持程度由具体任务的独立验收规则检查。

## 3. 核心类与对外接口

| 文件 / 类 | 作用 | 谁调用 |
| --- | --- | --- |
| factory.py / create_rag_service | 创建依赖并绑定可信作用域 | CLI / 宿主入口 |
| manager.py / RagManager | 对外门面：导入、查询、读取、删除、维护 | 工具适配器 / 维护入口 |
| loaders.py / load_document | 文档转结构化 Block，保留位置 | Manager |
| chunking.py / StructuredChunker | 结构优先切分并执行 token 预算 | Manager |
| lexical.py / ChineseLexicalAnalyzer | 中文分词和安全 FTS 查询表达式 | Store / Retriever |
| sqlite_store.py / SQLiteRagStore | 版本、原文、FTS、任务、可见性校验 | Manager / Indexer / Retriever |
| indexer.py / RagIndexer | 批量索引、有限重试、完成后发布 | Manager |
| retrieval.py / HybridRetriever | 双路候选、RRF、回表、去重、查询向量缓存 | Manager |
| vector_store.py / QdrantRagIndex | 向量批量写入和过滤查询 | Indexer / Retriever |
| infrastructure/embedding.py / LocalEmbeddingClient | 共用模型加载、token 统计、编码和向量校验 | RAG / Memory 的工厂 |
| tool_adapter.py / register_rag_tools | 注册 search_knowledge / get_knowledge_chunk | Agent 组装入口 |
| service.py / RagService | 面向调用方的 Protocol，不实例化协议 | 后续替换实现与类型约束 |

主要接口：

```python
rag.ingest(path, process=True)           # 导入；默认尝试处理任务，检查 report.status
rag.ingest(path, process=False)          # 只暂存，适合批量导入
rag.process_index_jobs(limit=10)         # 显式执行本作用域内持久化任务
rag.retry_failed_jobs()                  # 维护入口修复问题后重试
rag.search_details(query, limit=5)       # SearchReport：evidence / mode / warnings
rag.search(query, limit=5)               # 便捷的 Evidence 列表
rag.get_chunk(chunk_id)                 # 当前有效原文，不能读取旧版/其他作用域
rag.get_neighbors(chunk_id, radius=1)   # 同版本最多两侧各两个片段
rag.assess(question, evidence)          # 引用完整性诊断，不能代替任务验收
rag.remove_document(document_id)        # 逻辑失效
rag.close()                            # 释放数据库和本地 Qdrant 文件锁
```

## 4. 对象怎样串起来：从入口读代码

1. 先看 __main__.py：创建资料，导入，再打印搜索报告，看清输入、输出与来源。
2. 看 factory.py：RagConfig、共享模型、切分器、Store、Index、Indexer 和 Retriever 怎样注入 Manager。
3. 看 manager.py 的 ingest()，顺着 loaders.py、chunking.py、store.stage()、indexer.process() 追一遍发布过程。
4. 看 retrieval.py 的 search()：关键词与向量分别返回 ID，RRF 合并，get_many() 回原文库确认有效性。
5. 看 tool_adapter.py：绑定好的 Manager 被包装成两个普通工具，再交给现有 ToolExecutor。
6. 看 test_rag_system.py 和 test_rag_integration.py：用更新、失败、重启、删除与越权例子验证边界。

已有 Responses 执行循环无需增加专门的 RAG 分支：

```python
from full_agent.config import load_rag_config
from full_agent.rag_system.factory import create_rag_service
from full_agent.rag_system.tool_adapter import register_rag_tools
from full_agent.tool_system.factory import create_tool_registry, create_readonly_executor

with create_rag_service(load_rag_config(), user_id="learner", kb_id="agent-notes") as rag:
    registry = create_tool_registry()
    register_rag_tools(registry, rag)
    tools = create_readonly_executor(registry)  # 注册完成后再创建授权快照
    # tools 注入现有 ModelStepExecutor(model, tools)。
    # PlanStep.required_tools 必须包含 search_knowledge / get_knowledge_chunk。
    # Agent 必须在 with 内运行，任务验收器按当前 rag 检查引用与答案支持程度。
```

这里由宿主入口明确选择知识库；没有在通用 CLI 中默认挂载用户资料，也没有把自动检索写入 Runtime。
测试已覆盖真实 RAG 工具通过 ModelStepExecutor 的 function_call / function_call_output 返回到下一轮模型请求。

## 5. 配置、运行与验证

安装 `full_agent/requirements.txt`，或单独安装 `rag_system/requirements.txt`。
固定模型版本和缓存与 Memory 共用；若尚未准备模型，可使用已有入口显式下载：

```bash
.venv/bin/python -m full_agent.memory_system --prepare-model
.venv/bin/python -m full_agent.rag_system             # 临时库、真实 FTS、无模型下载
.venv/bin/python -m full_agent.rag_system --semantic  # 真实 BGE + Qdrant，要求已缓存模型
```

RAG 不调用生成模型或付费 Embedding API。Python 没有 C++ 编译步骤；用 compileall 做语法编译检查。
可选根配置由入口 load_rag_config() 加载，相对路径以 config.json 所在目录为准，模块不隐式读取 key：

```json
{
  "rag": {
    "database_path": "full_agent/data/rag.sqlite3",
    "vector_path": "full_agent/data/rag_vectors",
    "semantic_enabled": true,
    "chunk_tokens": 360,
    "overlap_tokens": 40,
    "candidate_limit": 20,
    "batch_size": 32
  }
}
```

默认 RAG 与 Memory 使用不同 Qdrant 目录，避免同一路径被两个本地客户端同时打开的文件锁冲突。
首版按单进程、单索引处理者使用，同一 RAG vector_path 不可同时启动多个独立客户端；多用户请求应由宿主管理连接，
更大规模改用 Qdrant 服务模式。数据与模型缓存均在被 Git 忽略的 data 下。

```bash
.venv/bin/python -m compileall -q full_agent
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -q
```

本次新增 31 项 RAG 相关测试，其中 2 项使用真实本地 BGE/Qdrant；
后续加入 Runtime 恢复、自动记忆、Skill、评估、压缩校准和可靠性增量后，当前全工程共 189 项。
覆盖结构与长度预算、文字 PDF 来源、中文与标识符检索、版本发布、索引失败/重试/重启、查询缓存、
用户与知识库隔离、旧向量过滤、删除、引用篡改以及现有 Responses 工具循环接入。
未启用 RUN_LOCAL_EMBEDDING_TESTS 时跳过 4 项真实模型集成测试；这些测试不需要生成模型 API key。

# Memory System 整体设计说明

## 一、Memory System 是做什么的

Memory System 负责把交互经历和已经确认的事实保存下来，并在后续任务中取回。
本版实现三类记忆：

| 类型 | 保存什么 | 生命周期和用途 |
| --- | --- | --- |
| 会话记录 | 用户消息、模型原生输出项、工具调用和结果的 JSON | 按 session 顺序持久化，保留 call_id 和原文，支持分页读取 |
| 工作记忆 | 当前任务的已知事实、待解决问题、来源引用 | 按 run 隔离，让同一任务可以重新读取已保存的进展 |
| 长期记忆 | 用户明确确认的偏好、约束和事实 | 按 user 隔离，支持去重、版本更新、检索和逻辑遗忘 |

记忆系统提供“保存和召回”；上下文系统随后决定“本轮选哪些信息、用多少 token、怎样组装”。
本版不自动总结整段对话，不自行判断什么值得永久保存，也不实现 Agent 主循环。
自动策略只在调用方明确提供候选抽取器时写入长期事实。
工作记忆保存成功也不等于完成了 Runtime 检查点：执行位置、工具副作用和恢复策略仍需 Runtime 管理。

## 二、实现思路：架构上的技术要点

采用 **SQLite 原文库 + 本地 Embedding + Qdrant 向量索引**，各自承担明确职责：

```text
调用方 / 未来的 Runtime
    |
    v
MemoryManager（参数检查、统一业务入口）
    |                         |
    v                         v
SQLiteMemoryStore       MemoryRetriever
原文、归属、当前版本       精确/词项候选 + 语义候选
    |                         |
同一事务写入索引任务         Qdrant 候选 version_id
    |                         |
    v                         v
MemoryIndexer          回 SQLite 校验归属、有效状态、当前版本
    |                         |
LocalEmbeddingClient          v
    |                    返回记忆候选
QdrantMemoryIndex              |
                         未来的上下文系统筛选
```

SQLite 是事实依据，Qdrant 是可以重建的索引。即使向量更新失败，记忆原文仍然存在；
即使旧向量暂未删除，查询也不能把已失效或属于别人的记忆返回给调用方。

### 1. 隔离和来源校验

- 公共操作显式传入 `user_id`，会话绑定用户，任务绑定会话及用户，不能重新绑定。
- 工作记忆按 `run_id` 隔离，长期记忆按 `user_id` 隔离；Qdrant 查询先按用户过滤，结果再回库检查。
- `SourceRef` 保存来源 ID、类型和可选位置。`conversation_message` 类型会检查消息存在且属于同一用户；其他外部来源由调用方保证可信。
- `user_id` 必须来自可信入口；这套归属检查本身不是登录认证，不能直接相信模型提交的用户 ID。

### 2. 用逻辑 ID 和版本 ID 分开管理事实

| 标识 | 含义 | 什么时候变化 |
| --- | --- | --- |
| `memory_id` | 一条长期事实的身份 | 首次创建，后续修正保持不变 |
| `version_id` | 某次事实内容的不可变版本 | 首次保存及每次有效修正都创建新 UUID |
| `version` | 同一条记忆的版本序号 | 从 1 递增 |
| `fact_key` | 调用方约定的稳定业务键，例如 learning.daily_minutes | 同一事实保持不变，在 user + kind 范围内唯一 |
| 工作记忆 `revision` | 一个任务的工作记忆修订号 | 每次成功保存递增，与长期记忆版本不同 |

更新时传 `expected_version_id`。数据库发现当前版本已变化就报 `MemoryConflict`，
让调用方重新读取后决定如何合并，避免较旧结果覆盖新事实。
相同内容和结构化 value 重复写入不会产生新版本；来源变化本身不会创建版本。
没有 `fact_key` 的记录也按用户、类别、内容和值去重，不做模型驱动的语义合并。

### 3. SQLite 和向量库通过持久化任务同步

`remember()` 在一个 SQLite 事务中完成版本写入、当前版本指针更新及索引任务入队。
它不立即调用 Embedding，不把模型加载时间放进数据库事务，也不假装两个数据库可以一起提交。

调用方显式执行 `process_index_jobs()`，`MemoryIndexer` 才读取任务、编码文本并更新 Qdrant。
失败任务保留通用错误码，按退避时间重试，最多自动尝试 3 次；之后需要显式 `reindex(user_id)` 重新安排。
`IndexReport` 返回本批完成数、失败数及剩余未完成数，其中剩余数包含达到重试上限的失败任务。

`reindex()` 依据 SQLite 当前状态重新安排有效版本写入和过期版本清理，
也用于模型切换、失败任务恢复。它只入队，不会自动运行同步。
调用方需按批次继续处理，待重试任务需等到 `next_retry_at`，不能无限忙循环。

### 4. Embedding 用什么、编码哪些信息

默认使用本地 CPU 模型 `BAAI/bge-small-zh-v1.5`，固定到提交
`7999e1d3359715c523056ef9478215996d62a620`，输出 512 维归一化向量。
不调用付费 Embedding API，不使用根配置中的生成模型 key；首次需要下载模型，运行消耗本机资源。

**只对当前版本的 `content` 原文做 Embedding。** `value`、用户 ID、来源 ID、时间戳等不拼进向量输入。
例如 `value={"minutes": 60}` 的含义应同时写进原文“用户每天可以学习一小时”，不能只把语义藏在结构化值里。
查询文本单独加检索指令，记忆原文不加查询前缀。

模型延迟加载，普通导入和 SQLite 演示不下载模型。
首次通过 `--prepare-model` 显式允许下载；常规编码只读本地缓存，缺少缓存就报告不可用。
模型版本要求固定的 40 位提交 SHA；模型、版本、维度、查询前缀和编码规则共同组成集合指纹，避免混用不同向量空间。
超过 512 token 的输入明确失败，调用方应拆分为有意义的短事实，不静默截断后假装完整索引。

### 5. 召回与降级

1. 有 `fact_key` 时直接走 SQLite 精确查询，不调用 Embedding。
2. 普通问题先获取基础词项候选，中文按字、英文按词匹配；这只是学习版基础检索。
3. 开启语义能力时，查询编码后向 Qdrant 检索候选版本。
4. 按 SQLite 当前版本、用户、类别及有效状态过滤语义结果，再用排名融合合并候选。
5. `recall_details()` 返回 records、mode 和 warnings；`recall()` 只返回 records。

向量库/模型不可用时退回词项检索并带 `SEMANTIC_UNAVAILABLE`，索引未完成时带 `INDEX_JOBS_PENDING`。
关闭语义能力不生成假向量；SQLite 仍记录索引任务，便于以后启用再同步。
当前召回有候选数量上限、没有语义相关性阈值，因此返回的是候选，不保证每条都应放进提示词。
相关性再筛选和 token 预算留给上下文系统。

### 6. 遗忘和部署边界

`forget()` 先在 SQLite 标记无效，立即停止正常召回，再安排所有历史版本及曾使用集合的向量删除。
原文、历史版本、会话记录仍保留；这是**逻辑遗忘，不是物理擦除**。
`get()` 是按 ID 检查状态的管理接口，仍可读取同一用户已遗忘记录及其 `active=False` 标记。

当前使用 Qdrant 本地磁盘模式，采用单进程、单索引执行者的学习部署方式；没有后台线程或常驻队列消费者。
以后多进程部署需要独立向量服务及索引任务领取机制，本版不声称已经具备这些能力。

### 7. 数据怎么存

| SQLite 表 | 关键字段与职责 |
| --- | --- |
| `sessions` | session_id、user_id，固定会话归属 |
| `working_memories` | run_id、session_id、user_id、facts/questions/sources JSON、revision |
| `conversation_messages` | message_id、session_id、run_id、sequence、原始 payload JSON |
| `memories` | memory_id、user_id、kind、fact_key、current_version_id、active、去重 hash |
| `memory_versions` | version_id、memory_id、version、content、value JSON、source JSON |
| `memory_index_jobs` | version_id、index_name、operation、status、attempts、next_retry_at、错误码 |

不另建 `memory_embeddings` 表：向量保存在 Qdrant，SQLite 的索引任务记录版本和集合的同步状态。
Qdrant 每个 point 以 `version_id` 为 ID，payload 保存 user_id、memory_id、version_id、kind，
不把它当作记忆原文和有效状态的权威副本。

数据库启用外键、WAL 和显式写事务，schema 版本保存在 `PRAGMA user_version`。
当前只支持新建和版本 1；以后变更表结构需要增加正式迁移，不能直接用新建表代替迁移。

## 三、各个类分别负责什么

| 文件 / 类 | 作用 | 主要被谁调用 |
| --- | --- | --- |
| `factory.py` / `create_memory_service` | 根据 MemoryConfig 创建并连接存储、编码器、索引、召回器和管理器 | CLI、Runtime |
| `service.py` / `MemoryService` | 定义调用方依赖的协议，不负责实例化 | Runtime / AutomaticMemory |
| `manager.py` / `MemoryManager` | 统一业务入口，检查标识、大小及参数边界 | 调用方 |
| `models.py` | MemoryRecord、WorkingMemory、ConversationMessage、RecallResult、IndexReport | 各层交换数据 |
| `sqlite_store.py` / `SQLiteMemoryStore` | 管理表结构、归属、事务、版本与索引任务 | Manager、Retriever、Indexer |
| `embedding.py` / `LocalEmbeddingClient` | 兼容导入入口；实现已提取到 infrastructure/embedding.py，保留集合身份 | Retriever、Indexer |
| `vector_store.py` / `QdrantMemoryIndex` | 向量集合的创建、查询、写入和删除 | Retriever、Indexer |
| `retrieval.py` / `MemoryRetriever` | 获取候选、回库校验、排名融合和降级提示 | Manager |
| `indexer.py` / `MemoryIndexer` | 消费持久化任务，处理失败和过期版本 | Manager |
| `policy.py` / `AutomaticMemory` | 步骤前按用户召回，验证后处理调用方明确候选 | Runtime / ModelStepExecutor |
| `errors.py` | 定义不可访问、更新冲突、语义不可用等错误 | 调用方判断如何处理 |
| `__main__.py` | 展示保存、更新、重开和遗忘的完整生命周期 | 学习入口 |

`MemoryManager` 对外接口按用途分为：

- 会话：`open_session`、`start_run`、`append_message`、`get_conversation`。
- 工作记忆：`read_working`、`save_working`，保存时使用读取到的 revision。
- 长期记忆：`remember`、`get`、`recall`、`recall_details`、`forget`。
- 索引与资源：`process_index_jobs`、`reindex`、`close`，支持 with 自动关闭。

## 四、这些对象怎样交互串起来

### 1. 一条事实的完整流转

以“每天学习一小时，后来改成两小时”为例：

1. 入口创建 MemoryManager，打开 user/session，启动 run。
2. 用户消息到来后用 `append_message()` 保存原始项，得到可追溯的 message_id。
3. 调用方确认用户要长期保存，再 `remember()`：首次创建 memory_id、version_id=v1 和索引任务。
4. 调用方运行索引同步：Indexer 读取 v1 原文，Embedding 编码，Qdrant 保存 v1 向量。
5. 下一次任务构建上下文前，`recall_details()` 召回并回库校验，返回当前偏好。
6. 用户明确改成两小时：保存新消息，携带 expected_version_id=v1 更新；memory_id 不变，新增 v2。
7. SQLite 立即只认 v2；索引同步随后删除旧向量、写入新向量。期间不会返回 v1。
8. 用户要求忘记：`forget()` 立即使该事实退出召回，同步任务稍后清理向量。

### 2. 触发时机

触发时机由调用方控制：

| 事件 | 调用什么 |
| --- | --- |
| 用户消息、模型输出项、工具结果产生 | 立即 append_message，不必等整轮结束 |
| 构建本轮模型上下文之前 | 读工作记忆、取所需会话记录、召回长期候选 |
| 任务事实或待解决问题发生变化 | save_working |
| 用户明确确认、修正或要求遗忘 | remember / forget，不是每轮全部写长期记忆 |
| 长期记忆写入之后、空闲期或显式维护时 | 按批次 process_index_jobs |

基础 Runtime 已接入 session/run、原始交互和工作进度保存。
`policy.py / AutomaticMemory` 可自动执行步骤前召回与验证后候选处理：

```text
Task + Step + Fix feedback
          |
          v
AutomaticMemory.recall_for_execution()
          |
   当前 user 的有效记录 -> 去重 -> ContextItem(kind=memory)
          |
      模型执行与独立验收
          |
   失败：不写长期记忆
   通过：CandidateExtractor 明确提交候选 -> expected_version_id -> remember
```

自动召回只接受与可信 `ExecutionContext.user_id` 一致的当前有效记录。
长期写入默认关闭候选抽取；模型生成的自由文本不会被自行升级为事实。
调用方可用 `MemoryCandidate` 明确提交“用户明确陈述”“调用方提供的事实”或“已验证产物”。
版本冲突保留为后处理报告，不静默覆盖；遗忘仍需显式 `forget()`。
索引维护仍由 `process_index_jobs()` 在空闲期或维护入口按批次执行。

### 3. 运行和阅读顺序

在仓库根目录，先运行不需要模型、向量依赖或配置文件的演示：

```bash
python3 -m full_agent.memory_system
```

需要验证真实语义链路时安装可选依赖；CPU 环境可以先安装 CPU 版 torch：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r full_agent/requirements.txt
.venv/bin/python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/bin/python -m pip install -r full_agent/memory_system/requirements.txt
.venv/bin/python -m full_agent.memory_system --prepare-model
.venv/bin/python -m full_agent.memory_system --semantic
```

默认演示使用临时数据库和向量目录，退出后删除；下载的模型保留在忽略提交的缓存中。
可用 `--data-dir full_agent/data/demo` 保留演示数据。每次演示创建独立的示例用户。

入口可显式调用 `load_memory_config()` 读取根 `config.json` 的可选 memory 对象；
不传配置时使用 MemoryConfig 默认值。下面只展示新增部分，原有 model/base_url/key 保留在本地：

```json
{
  "memory": {
    "database_path": "full_agent/data/memory.sqlite3",
    "vector_path": "full_agent/data/memory_vectors",
    "model_cache_path": "full_agent/data/models",
    "semantic_enabled": true
  }
}
```

路径相对配置文件所在目录解析。演示需 `--config config.json` 才读取文件，
语义演示仍通过 `--semantic` 显式开启；本实现不改写该文件。

阅读代码建议依次看：

1. `__main__.py`：先看调用顺序及每次返回的 ID、版本和状态。
2. `models.py`、`service.py`：理解调用方拿什么数据、能调用哪些接口。
3. `factory.py`、`manager.py`：看对象怎样创建和连接，参数在哪校验。
4. `sqlite_store.py`：看原文、版本和索引任务如何一次提交。
5. `indexer.py`、`embedding.py`、`vector_store.py`：看向量怎样从原文产生并持久化。
6. `retrieval.py` 和测试：看候选如何过滤，更新、遗忘和失败场景如何保证正确性。

### 4. 验证范围

```bash
# 常规回归，不下载模型；缺少可选依赖时跳过 Qdrant 用例
python3 -m unittest discover -s full_agent/tests -v

# 先准备好依赖和本地模型，再显式启用真实语义集成测试
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v
```

记忆系统与后续 Runtime、自动策略、Skill、评估、上下文和可靠性增量完成后，当前全工程共 189 项测试。记忆相关测试包含 2 项真实模型集成测试，覆盖用户隔离、原始交互、消息幂等、
版本冲突、事务回滚、重启持久化、遗忘、索引重试、模型集合切换和超长输入拒绝。
普通 Qdrant 测试使用明确标注的测试编码器，只验证索引及过滤规则；真实集成测试另行验证 BGE 的语义检索。
规划与基础 Harness、RAG、上下文、评估和跨进程 Runtime 已另行实现。
自动策略只负责记忆边界；副作用恢复和任务检查点见 ../runtime/README.md。

# 模块化 Agent 学习工程

当前已实现工具、记忆、规划、RAG、上下文与 Observability 系统，连通 Plan/Build/Verify/Fix 基础 Runtime，
可以追踪独立验收的多步骤任务。长期记忆自动召回与跨进程状态恢复仍待实现。
接口使用 Python `Protocol` 描述；后续新增实现类，不实例化协议，也不返回虚构结果。

## 查看骨架

在工程根目录运行，Python 3.10 及以上即可，无需额外依赖：

```bash
python3 -m full_agent
python3 -m full_agent --check-config
```

第一条显示当前模块状态；第二条只校验根目录 `config.json` 的 `model`、
`base_url`、`key`，不打印值、不联网。现有配置、miniloop 和 toolloop 保持原样。
记忆 Embedding 使用本地 CPU 模型，不假设生成模型服务同时支持 Embedding。

安装 full_agent/requirements.txt 后，可运行六个独立演示：

```bash
python3 -m full_agent.tool_system
python3 -m full_agent.memory_system
python3 -m full_agent.planning_system
python3 -m full_agent.rag_system
python3 -m full_agent.context_system
python3 -m full_agent.observability
```

第二条演示 SQLite 记忆生命周期，不下载模型。真实本地语义演示、依赖安装和可选 memory 配置见
[Memory System 整体设计说明](memory_system/README.md)。
第三条使用脚本模型和真实计算器，展示修复、重规划与独立验收，详见
[Planning System 与 Harness 整体设计说明](planning_system/README.md)。真实生成模型通过 --live 显式开启。
第四条使用临时资料和真实 FTS，不下载模型；--semantic 使用已缓存 BGE 与 Qdrant。详见
[RAG System 整体设计说明](rag_system/README.md)。
共享模型编码已提取到 infrastructure/embedding.py，Memory 保留原导入路径及已有集合身份。

## 包的职责

| 包 | 负责 | 主要数据与接口 |
| --- | --- | --- |
| `tool_system` | 已实现：注册、参数校验、受控执行、错误反馈 | ToolSpec / ToolCall / ToolResult / ToolService |
| `memory_system` | 已实现：会话/工作记忆、版本化事实、语义召回与索引同步 | MemoryRecord / WorkingMemory / MemoryService |
| `planning_system` | 已实现：结构化计划、依赖、重规划及独立验收 | TaskSpec / Plan / PlanStep / VerificationReport / PlanningService |
| `rag_system` | 已实现：文档切分、版本化索引、混合检索和来源校验 | Evidence / IngestReport / RagService |
| `context_system` | 已实现：预算、整组选择、旧工具历史预览、请求组装和快照 | ContextItem / ContextBudget / ContextSnapshot / ContextService |
| `llm` | 已实现：可选 Responses API 适配、原生输出和用量 | ResponsesModelClient / ModelResponse / ModelClient |
| `runtime` | 已实现：四阶段循环、执行限制、进程内快照 | AgentState / AgentServices / Agent / RunControl / CheckpointStore |
| `observability` | 已实现：事件存储、轨迹关联、脱敏与查询 | AgentEvent / EventSink / EventQuery / JsonlEventStore |
| `core` | 真正跨系统共用的 ID、来源引用和事件 | ExecutionContext / SourceRef |

各系统的 `models.py` 放数据模型，`service.py` 放对外协议。
工具系统已经拆出 factory、registry、validation、policy、executor、adapter 与 builtin 工具。
内置 `calculate`、`read`、`write`、`fetch`、`web_search` 和 `shell` 六个工具。
`create_tool_registry(workspace, search_api_key=...)` 集中注册内置工具，`create_readonly_executor(registry)` 为创建时
已注册的全部只读工具生成授权名单；需要更窄的权限时，仍可显式配置 Policy。
`create_executor(registry, allowed_permissions=...)` 支持按类别授权写入等操作；Shell 归入
`destructive`，需要显式授权。工作目录检查不等于主机沙箱。
根目录配置可选增加 `tools.workspace` 和 `tools.web_search.api_key`（当前接 Tavily），
由入口调用 `load_tool_config()` 后注入；工具内部不加载模型配置。
记忆系统由 factory、manager、sqlite_store、embedding、vector_store、indexer 和 retrieval 组成。
SQLite 保存原文、归属、版本和持久化索引任务；固定版本的本地 BGE 模型编码原文，Qdrant 本地模式保存向量。
create_memory_service() 统一组装对象；调用方显式记录交互、保存确认事实并处理索引任务。
向量命中必须回 SQLite 校验当前版本和有效状态，再由上下文系统筛选。
规划系统负责计划和规则，Runtime 的 ModelStepExecutor 执行步骤，VerificationRegistry 独立验收。
TaskSpec 固定原始要求；重新规划只复用仍有效的已验证结果，变化会沿依赖传播。
其他系统随着实现增加再拆出 compression 等文件，不预建空文件。
包根不批量重导出内部类型，使用明确的模块导入路径。

## 依赖和数据流

```text
CLI / main：加载配置、创建实现、注入依赖
    |
    v
当前 Runtime：Plan -> Build -> Verify -> 下一步 / 完成
                ^       |        |
                |       +--------+-> Fix -> Verify
                +---------- 重新规划 / 等待 / 预算耗尽

RAG 工具可接入现有 Runtime，每轮调用已接入上下文构建：

记忆、计划、工具结果、检索证据 -> ContextRequest -> ContextSnapshot
ContextSnapshot.request -> ModelClient -> 原生模型输出 -> Runtime
Runtime -> ToolService -> RAG 适配工具 -> RagService
```

- 各个系统不直接互相调用；由 Runtime 或入口创建的适配工具连接，Observability 通过事件出口旁路记录执行过程。
- 规划器提出步骤与完成条件，不直接执行工具。
- RAG 返回证据，Runtime 决定是否继续检索或结束，不嵌套独立 Agent 循环。
- 记忆负责保存与召回，上下文负责选择本轮使用的信息。
- Runtime 持有执行限制；下层操作也需有超时，但不能自行无限重试。
- 状态持久化与长期记忆是不同职责，当前 CheckpointStore 只提供进程内快照。
- 当前规划、重规划与步骤执行的每轮请求均由 RunControl 构建 ContextSnapshot；RAG 通过工具接入，额外 Memory/RAG 候选可由宿主 context_provider 提供。

## 执行状态

```text
created -> planning -> running -> verifying -> completed
                ^         |          |
                |         |          +-> fixing -> verifying
                +---- replanning <---+

其他终态：waiting_user / failed / exhausted
```

阶段调度和共享预算已经实现；步骤产物通过独立验收后才能解锁依赖步骤，任务结束前重新检查产物及整体验收规则。
没有就绪步骤不代表完成，无法验证不等于通过。当前只启动新任务，不支持暂停后的中间状态恢复。

## 上下文系统已实现的约定

1. 宿主 Gather 提供候选 -> Select 筛选 -> Summarize 旧工具历史预览 -> Construct 组装。
2. 构建后校验总预算，统计指令、工具定义、参数和历史，预留输出及安全余量。
3. 区分可信指令与外部资料，不把检索内容提升为系统指令。
4. 模型原生输出按需保留，function_call 与 function_call_output 使用 call_id 对应。
5. 当前工具交互组不能任意拆分或重排；较早已完成的交互才允许整体压缩。
6. 快照记录选入、排除原因和压缩项；原始历史另行持久化，摘要不替代原文。

## 存储计划

- SQLite 已实现会话、工作记忆、长期事实和索引任务；Runtime 可将计划、产物与报告写为交互记录。
- 结构化任务、计划和检查点的持久化表及跨进程恢复仍待实现。
- Qdrant 本地磁盘索引：已用于长期记忆召回，当前按单进程、单索引执行者使用。
- RAG 文档检索已使用独立 SQLite、Qdrant 目录和集合，不与长期记忆混存。
- 文件：长工具结果、模型请求快照、JSONL 事件与生成产物。
- 真实 API key 不进入快照和日志。data 运行产物忽略提交。
- 副作用操作恢复需要执行记录与幂等策略，不能只靠重放历史保证不重复执行。

## 后续实现顺序

| 阶段 | 内容 | 验收方式 |
| --- | --- | --- |
| 已完成 | 工具系统 | 注册、参数错误、正常执行和失败结果可单独验证 |
| 已完成 | 独立记忆系统 | 版本、归属、重启、遗忘和真实本地语义召回可单独验证 |
| 已完成 | 规划、模型适配与基础 Harness | 分步执行、修复、有限重规划和独立验收 |
| 已完成 | 上下文预算与请求组装 | 必需项、完整交互组、阶段配额、快照及超预算停止 |
| 已完成 | Observability | JSONL/内存事件存储、运行关联、脱敏及按 run/span/call 查询 |
| 下一步 | 自动记忆召回与写入策略 | 可信用户作用域、有效事实筛选与明确确认 |
| 后续 | Runtime 状态存储 | 执行状态与记忆分离，实现恢复与副作用处理 |
| 已完成 | RAG 系统 | 结构化切分、版本发布、FTS/向量混合召回和可追溯来源 |
| 6 | 上下文压缩、恢复与评估 | 小预算任务、检查点恢复、固定任务回归 |

事件日志已接入 Runtime；持久化检查点和跨进程恢复仍待实现。
所有阶段继续使用单 Agent；Skill、模型训练和自动进化后续按需要接入。

常规测试：`python3 -m unittest discover -s full_agent/tests -v`。
准备本地模型后，使用 `RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v`
运行全部 157 项测试，包含 4 项真实模型集成测试。

贯穿场景：根据本地 Agent 资料、已有学习进度和每天一小时的限制，
生成三天学习计划、引用来源，并记住用户明确的学习进度。

## 剩余模块与后续能力

| 模块 / 能力 | 当前情况 | 后续具体作用 |
| --- | --- | --- |
| observability | 已有 EventSink/EventQuery、内存与 JSONL 后端 | 记录运行阶段、模型/工具动作、耗时、用量、验证与上下文选择；默认不写正文，需要时显式开启 |
| Runtime 持久化与恢复 | 只有进程内 CheckpointStore；会话记录不等于可恢复状态 | 保存计划、尝试、验证和执行记录，重启后恢复；对写入/Shell等副作用设计确认与幂等，防止重放 |
| 记忆自动策略 | Memory 已实现；调用方显式存取 | 每步召回相关事实、跨会话提取候选记忆，决定何时确认、更新和遗忘，避免把模型猜测写成事实 |
| 上下文高级压缩 | 已有预算筛选、旧工具预览、来源快照 | 增加自然语言摘要、来源取回、实际 usage 校准和溢出后的有限重规划，改善长任务连续性 |
| 评估与回归 | 已有各系统自动测试；没有独立评估包 | 建立固定任务集，衡量任务成功率、RAG 命中、事实一致性、延迟与 token 成本 |
| Skill / 多 Agent / 训练 | 未新增独立包 | 按任务需要封装可复用流程，之后再考虑协作和训练；不作为当前单 Agent 基础运行的前提 |

推荐下一步做 Runtime 状态恢复、自动记忆策略及基于运行数据的上下文优化。
本次上下文完整设计见 [Context System 整体设计说明](context_system/README.md)。
Observability 事件设计与查询见 [Observability 整体设计说明](observability/README.md)。

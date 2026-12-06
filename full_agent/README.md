# 模块化 Agent 学习工程

当前阶段已建立工程骨架，并完成工具调用系统；其余四个能力系统、模型访问、
日志及检查点尚无具体实现，不能执行完整用户任务。
接口使用 Python `Protocol` 描述；后续新增实现类，不实例化协议，也不返回虚构结果。

## 查看骨架

在工程根目录运行，Python 3.10 及以上即可，无需额外依赖：

```bash
python3 -m full_agent
python3 -m full_agent --check-config
```

第一条显示待实现模块；第二条只校验根目录 `config.json` 的 `model`、
`base_url`、`key`，不打印值、不联网。现有配置、miniloop 和 toolloop 保持原样。
后续接入 Embedding 时再增加独立配置，不假设生成模型服务同时支持 Embedding。

工具系统可离线演示：

```bash
python3 -m full_agent.tool_system
```

## 包的职责

| 包 | 负责 | 主要数据与接口 |
| --- | --- | --- |
| `tool_system` | 已实现：注册、参数校验、受控执行、错误反馈 | ToolSpec / ToolCall / ToolResult / ToolService |
| `memory_system` | 会话、工作记忆、长期事实的保存召回与更新 | MemoryRecord / WorkingMemory / MemoryService |
| `planning_system` | 结构化计划、依赖、评估和重规划 | Plan / PlanStep / Assessment / PlanningService |
| `rag_system` | 文档导入、索引、检索和证据评估 | Evidence / IngestReport / RagService |
| `context_system` | GSSC、预算、压缩、请求组装与检查 | ContextItem / ContextBudget / ContextSnapshot / ContextService |
| `llm` | Responses API 请求、原生输出和用量 | ModelResponse / ModelClient |
| `runtime` | 唯一外层循环、状态流转、限制和检查点 | AgentState / AgentServices / Agent / CheckpointStore |
| `observability` | 事件、轨迹和敏感字段过滤 | AgentEvent / EventSink |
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
其余系统随着实现增加再拆出 retrieval、compression 等文件，不预建空文件。
包根不批量重导出内部类型，使用明确的模块导入路径。

## 依赖和数据流

```text
CLI / main：加载配置、创建实现、注入依赖
    |
    v
Runtime：加载状态 -> 规划 -> 构建上下文 -> 模型 -> 工具 -> 更新状态
    |                                                    |
    +--------------- 验证 / 重规划 / 等待 / 结束 <--------+

记忆、计划、工具结果、检索证据 -> ContextRequest -> ContextSnapshot
ContextSnapshot.request -> ModelClient -> 原生模型输出 -> Runtime
Runtime -> ToolService -> RAG 适配工具 -> RagService
```

- 五个系统不直接互相调用；由 Runtime 或入口创建的适配工具连接。
- 规划器提出步骤与完成条件，不直接执行工具。
- RAG 返回证据，Runtime 决定是否继续检索或结束，不嵌套独立 Agent 循环。
- 记忆负责保存与召回，上下文负责选择本轮使用的信息。
- Runtime 持有执行限制；下层操作也需有超时，但不能自行无限重试。
- 状态持久化与长期记忆是不同职责，CheckpointStore 单独定义。

## 执行状态

```text
created -> planning -> running -> verifying -> completed
                         |           |
                         |           +-> running / planning（验证失败）
                         +-> waiting_user / failed / exhausted
```

这些只是当前的数据定义；状态转换校验、暂停恢复与计数执行都待实现。
没有就绪步骤不代表完成；最终回答也要经过任务相关的验证。

## 上下文约定

1. Gather 收集 -> Select 筛选 -> Summarize 压缩 -> Construct 组装。
2. 构建后校验总预算，统计指令、工具定义、参数和历史，预留输出及安全余量。
3. 区分可信指令与外部资料，不把检索内容提升为系统指令。
4. 模型原生输出按需保留，function_call 与 function_call_output 使用 call_id 对应。
5. 当前工具交互组不能任意拆分或重排；较早已完成的交互才允许整体压缩。
6. 快照记录选入、排除原因和压缩项；原始历史另行持久化，摘要不替代原文。

## 存储计划

- SQLite：会话、用户记忆、任务、计划、步骤、检查点和文档元数据。
- 本地向量索引：文档检索，后续也可支持记忆召回；两类业务数据分开管理。
- 文件：长工具结果、模型请求快照、JSONL 事件与生成产物。
- 真实 API key 不进入快照和日志。data 运行产物忽略提交。
- 副作用操作恢复需要执行记录与幂等策略，不能只靠重放历史保证不重复执行。

## 后续实现顺序

| 阶段 | 内容 | 验收方式 |
| --- | --- | --- |
| 1 | 工具系统 | 注册、参数错误、正常执行和失败结果可单独验证 |
| 2 | 模型层、基础上下文与最小 Runtime | 两次连续工具调用，可看到完整请求与结果 |
| 3 | 状态存储与记忆系统 | 重启后召回明确偏好，工作记忆按任务隔离 |
| 4 | RAG 系统 | 导入本地资料、检索证据、返回可追溯来源 |
| 5 | 规划系统与任务验证 | 多步骤推进，失败后有限重规划 |
| 6 | 上下文压缩、恢复与评估 | 小预算任务、检查点恢复、固定任务回归 |

日志和检查点能力随 Runtime 逐步补充，不等所有模块完成后再添加。
所有阶段继续使用单 Agent；Skill、模型训练和自动进化后续按需要接入。

贯穿场景：根据本地 Agent 资料、已有学习进度和每天一小时的限制，
生成三天学习计划、引用来源，并记住用户明确的学习进度。

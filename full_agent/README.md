# 模块化 Agent 学习工程

当前已实现工具、记忆、Skill、规划、RAG、上下文与 Observability 系统，连通 Plan/Build/Verify/Fix 基础 Runtime，
可以追踪独立验收的多步骤任务，并支持自动记忆边界、SQLite 跨进程恢复、离线评估及协作取消。
Team System 进一步提供能力路由、SQLite 专用消息收件箱和有限并行的多 Worker 协作。
Application 进一步组装各 system，提供从学习档案、知识检索到独立验收的完整单 Agent 场景。
多 Agent 学习场景已把应用固定 DAG 接入 Team System：研究 Worker 先产出已验收来源，计划 Worker 再读取依赖并生成计划。
接口使用 Python `Protocol` 描述；后续新增实现类，不实例化协议，也不返回虚构结果。

## 查看骨架

在工程根目录运行，Python 3.10 及以上即可，无需额外依赖：

```bash
python3 -m full_agent
python3 -m full_agent --check-config
python3 -m full_agent demo --trace
python3 -m full_agent team-demo --trace
```

第一条显示当前模块状态；第二条只校验根目录 `config.json` 的 `model`、
`base_url`、`key`，不打印值、不联网。现有配置、miniloop 和 toolloop 保持原样。
第三条需要安装 full_agent/requirements.txt，运行脚本模型与真实各系统的单 Agent 贯穿演示；`--live` 显式使用真实模型。
第四条展示 Router、SQLite MessageBus、两个独立 Worker Runtime、依赖 artifact 与跨 Worker 验收；`--live` 切换真实模型。
记忆 Embedding 使用本地 CPU 模型，不假设生成模型服务同时支持 Embedding。

安装 full_agent/requirements.txt 后，可运行八个独立演示：

```bash
python3 -m full_agent.tool_system
python3 -m full_agent.memory_system
python3 -m full_agent.planning_system
python3 -m full_agent.rag_system
python3 -m full_agent.skill_system
python3 -m full_agent.context_system
python3 -m full_agent.observability
python3 -m full_agent.team_system
python3 -m unittest full_agent.tests.test_evaluation_system
```

第二条演示 SQLite 记忆生命周期，不下载模型。真实本地语义演示、依赖安装和可选 memory 配置见
[Memory System 整体设计说明](memory_system/README.md)。
第三条使用脚本模型和真实计算器，展示修复、重规划与独立验收，详见
[Planning System 与 Harness 整体设计说明](planning_system/README.md)。真实生成模型通过 --live 显式开启。
第四条使用临时资料和真实 FTS，不下载模型；--semantic 使用已缓存 BGE 与 Qdrant。详见
[RAG System 整体设计说明](rag_system/README.md)。
Skill 演示只解析本地 SKILL.md，展示技能摘要、规则选择、工具权限交集、输出校验和资源延迟加载，详见
[Skill System 整体设计说明](skill_system/README.md)。
共享模型编码已提取到 infrastructure/embedding.py，Memory 保留原导入路径及已有集合身份。

## 包的职责

| 包 | 负责 | 主要数据与接口 |
| --- | --- | --- |
| `tool_system` | 已实现：注册、参数校验、受控执行、错误反馈 | ToolSpec / ToolCall / ToolResult / ToolService |
| `memory_system` | 已实现：会话/工作记忆、版本化事实、语义召回与索引同步 | MemoryRecord / WorkingMemory / MemoryService |
| `planning_system` | 已实现：结构化计划、依赖、重规划及独立验收 | TaskSpec / Plan / PlanStep / VerificationReport / PlanningService |
| `rag_system` | 已实现：文档切分、版本化索引、混合检索和来源校验 | Evidence / IngestReport / RagService |
| `skill_system` | 已实现：清单解析、版本注册、规则选择、工具收窄和输出校验 | SkillManifest / SkillRef / SkillBinding / SkillService |
| `context_system` | 已实现：预算、整组选择、旧工具历史预览、请求组装和快照 | ContextItem / ContextBudget / ContextSnapshot / ContextService |
| `llm` | 已实现：可选 Responses API 适配、原生输出和用量 | ResponsesModelClient / ModelResponse / ModelClient |
| `runtime` | 已实现：四阶段循环、SQLite 检查点、租约、副作用恢复、取消与后台任务 | AgentState / Agent / RunControl / SQLiteCheckpointStore / BackgroundTaskService |
| `application` | 已实现：单 Agent 与两 Worker 学习计划应用、学习档案、知识入库、状态/取消/恢复入口 | AgentApplication / TeamApplication / LearningProfile |
| `team_system` | 已实现：静态能力路由、事务消息、DAG、并发 Worker、依赖产物与恢复 | AgentDescriptor / AgentTask / AgentRouter / SQLiteMessageBus / TeamCoordinator |
| `evaluation_system` | 已实现：固定场景、状态/产物/资源断言和基线回归 | EvaluationCase / EvaluationRunner / EvaluationSuite / RegressionReport |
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
Skill 系统从本地 `SKILL.md` 加载摘要，选中后将核心方法、受限工具和输出 schema 绑定到当前步骤。
技能版本与内容 hash 写入 AgentState；示例按上下文预算选择，大资源通过显式接口延迟读取。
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
- Skill 负责一类任务的方法、工具范围和输出契约；Runtime 决定当前步骤是否绑定，独立验收仍由 VerificationSystem 负责。
- Runtime 持有执行限制；下层操作也需有超时，但不能自行无限重试。
- 状态持久化与长期记忆是不同职责；SQLiteCheckpointStore 只保存可恢复执行状态、租约和取消请求。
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
没有就绪步骤不代表完成，无法验证不等于通过。run() 启动新任务，resume() 从检查点恢复；
已完成并验证的步骤不重跑，非幂等工具结果不明时以 side_effect_uncertain 安全失败。

## 上下文系统已实现的约定

1. 宿主 Gather 提供候选 -> Select 筛选 -> Summarize 旧工具历史预览 -> Construct 组装。
2. 构建后校验总预算，统计指令、工具定义、参数和历史，预留输出及安全余量。
3. 区分可信指令与外部资料，不把检索内容提升为系统指令。
4. 模型原生输出按需保留，function_call 与 function_call_output 使用 call_id 对应。
5. 当前工具交互组不能任意拆分或重排；较早已完成的交互才允许整体压缩。
6. 快照记录选入、排除原因和压缩项；原始历史另行持久化，摘要不替代原文。

## 存储与恢复

- SQLite 已实现会话、工作记忆、长期事实和索引任务；Runtime 同时把计划、产物与报告写为交互记录。
- SQLiteCheckpointStore 以版本化 JSON 保存 AgentState，并提供 run_id 租约、取消请求和失效 owner 检查。
- 工具执行前保存 in-flight 意图，成功返回后先保存 executed_calls；未知非幂等副作用不会被自动重放。
- 单份检查点默认上限 16 MiB；超限明确失败，大型产物后续拆到 artifact/content store。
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
| 已完成 | 自动记忆边界 | 可信 user 隔离、步骤前召回、验证后明确候选、版本冲突 |
| 已完成 | Runtime 状态存储 | 版本化 JSON、SQLite 检查点、租约、恢复与副作用处理 |
| 已完成 | RAG 系统 | 结构化切分、版本发布、FTS/向量混合召回和可追溯来源 |
| 已完成 | 上下文压缩、恢复与评估 | 摘要来源取回、实际 usage 校准、小预算与固定任务回归 |
| 已完成 | 可靠性基础 | 敏感工具批准、协作取消、后台 submit/status/cancel/resume |
| 已完成 | Skill System | SKILL.md 解析、版本注册、规则选择、工具权限交集、输出契约和延迟资源 |
| 已完成 | 多 Agent 基础协作 | 规则路由、原子占位、专用收件箱、租约、有限并行、独立 Runtime 与产物传递 |

事件日志、持久化检查点和跨进程恢复均已接入 Runtime。
每个 Worker 内部继续使用单 Agent 四阶段循环，TeamCoordinator 调度宿主提交的固定任务 DAG。
自动生成团队计划、动态重规划、远程 Worker、模型训练和自动进化后续按需要接入。

常规测试：`python3 -m unittest discover -s full_agent/tests -v`。
准备本地模型后，使用 `RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v`
运行全部 266 项测试，包含 5 项真实本地模型集成测试。

贯穿场景：根据本地 Agent 资料、已有学习进度和每天一小时的限制，
生成三天学习计划、引用来源，并记住用户明确的学习进度。

## 剩余模块与后续能力

| 模块 / 能力 | 当前情况 | 后续具体作用 |
| --- | --- | --- |
| observability | 已有 EventSink/EventQuery、内存与 JSONL 后端 | 记录运行阶段、模型/工具动作、耗时、用量、验证与上下文选择；默认不写正文，需要时显式开启 |
| Runtime 持久化与恢复 | 已完成 | 版本化状态、租约、SQLite 重启恢复、非幂等副作用保守处理 |
| 记忆自动策略 | 已完成基础策略 | 步骤前按用户召回；验证后只处理调用方明确候选，不自动写入模型猜测 |
| 上下文高级压缩 | 已完成基础增强 | 可插拔摘要、原文摘要与取回、usage 校准、一次性压缩/剔除边界 |
| 评估与回归 | 已完成基础框架 | 固定成功/Fix/Replan/预算/恢复场景，状态、产物、延迟和 token 回归 |
| Skill System | 已完成基础版本 | 本地 SKILL.md、版本、规则选择、工具权限、输出 schema、渐进加载和恢复固定版本 |
| 多 Agent 协作 | 已完成基础版本 | 固定 DAG、静态能力路由、SQLite 消息、Worker 隔离和产物传递 |
| 分布式协作 / 训练 | 后续能力 | 远程 Worker、共享 TPM/RPM 限流、动态团队规划、训练与自动进化 |

可靠性基础已包含 ToolApproval、cooperative cancel 和后台任务门面。
后续生产化重点是独立沙箱、多进程评估基线、持久化 artifact store 和真实服务级端到端评估。
本次上下文完整设计见 [Context System 整体设计说明](context_system/README.md)。
Observability 事件设计与查询见 [Observability 整体设计说明](observability/README.md)。
Runtime 恢复见 [Runtime 持久化、恢复与可靠性](runtime/README.md)；
固定场景与基线比较见 [Evaluation System](evaluation_system/README.md)。
Skill 清单、绑定和权限边界见 [Skill System 整体设计说明](skill_system/README.md)。
多 Worker 的路由、通信和恢复见 [Team System 整体设计说明](team_system/README.md)。
统一单 Agent 与多 Agent 入口、场景契约和代码阅读顺序见 [Agent Application 整体设计说明](application/README.md)。

# Agent Application 整体设计说明

这个包把现有各个 system 组装成一个可运行的单 Agent 应用。首个贯穿场景是：
读取用户确认的学习进度，检索本地 Agent 资料，生成三天学习计划，每天遵守时间限制，并引用实际原文。

## 一、这个应用层做什么

应用层负责加载配置、创建依赖、绑定用户身份、创建任务、保存会话，以及提供运行、状态、取消和恢复入口。
执行循环仍由 `runtime.Agent` 负责，规划、工具、记忆、RAG、上下文、Skill、Observability 各自保留原职责。
当前只实现学习计划这一种任务契约；验收通过表示满足此场景的程序检查，不代表已成为通用聊天或任意任务平台。

```text
python -m full_agent demo / run / resume
    -> create_application：组装配置、存储、模型和各 system
    -> AgentApplication：固定用户、会话和学习任务契约
    -> Agent.resume：读取持久化任务，取得执行租约
       -> PlanningService：生成步骤、依赖和验收规则
       -> ModelStepExecutor：绑定 Skill，召回记忆，组装上下文
          -> 模型请求工具 -> ToolExecutor -> RagService / calculate
          -> 工具结果返回模型 -> 步骤候选产物
       -> VerificationRegistry：独立检查 -> 下一步 / Fix / Replan
    -> 保存状态、会话输出和事件 -> 返回已验证计划
```

示例中 `research` 先检索，`compose` 依赖检索结果生成计划。
真实模式由模型规划步骤，代码负责验证步骤、权限和验收契约。

## 二、实现思路与技术要点

### 1. 单一组合根，明确依赖所有权

`factory.create_application()` 创建模型、记忆、知识库、工具执行器、技能管理器、上下文、检查点和事件存储，
最后注入已有 `AgentServices`。不让各 system 自行读根配置或启动新的 Agent 循环。
`ExitStack` 负责初始化失败后的回收以及正常退出时关闭数据库、索引和本应用创建的 SDK 客户端。
调用方注入的模型和事件后端由调用方管理。

### 2. 固定任务契约，模型不能改变验收标准

`LearningProfile` 保存用户明确提交的已学主题和每日分钟数。
提交时将档案 ID、版本、数值、执行模式、资源限制和绝对截止时间写入 `TaskSpec.constraints`，随检查点保存。
这是可信应用创建的契约，重规划只改变执行方案。恢复时继续使用原预算和截止时间，不重新获得完整预算。
截止时间从提交时计算，排队时间也计入；过期后应创建新任务。

### 3. 记忆召回与写入分开

档案通过 `remember_profile()` 显式写入，更新使用旧版本做冲突检查，相同值重复提交不会新增版本。
`LearningContext` 按用户、档案 ID 和版本精确读取，将档案标记为本轮必需资料，其他相关候选继续走 `AutomaticMemory`。
候选查询限制为 400 字符，避免将整个 JSON schema 当成向量查询。
执行前若档案已经更新或遗忘，应用要求重新提交任务，防止继续使用过期学习限制。
生成计划不会被自动记成用户已经完成学习；用户输入、输出、执行历史和工作记忆分别保存。

### 4. 通过工具检索，模型不能选择其他用户的知识库

RAG 门面在工厂绑定当前用户和固定 `learning` 知识库。模型只能提交查询和片段 ID。
应用只注册 `search_knowledge`、`get_knowledge_chunk` 和 `calculate`，均使用现有工具权限、校验和执行链路。
本场景不向模型开放文件写入、Shell 或网络搜索权限。
知识入库由宿主显式调用 `ingest()`，正常运行不会自动加入示例数据。

### 5. 让上下文有界，同时保留原始证据

每轮请求继续通过现有 Context System 选择、预算和快照。
额外通过 `learning_result_context()` 给依赖结果、修复候选和重规划反馈提供有界投影：

- 合并重复检索片段，最多提供 8 条原文预览，每条最多 1200 字符。
- 普通候选正文最多 6000 字符，显式记录截断标志和省略数量。
- 保留片段 ID、版本、来源和产物 ID，需要更多原文时可调用 `get_knowledge_chunk`。
- 原始 `StepResult`、工具返回和模型交互仍在检查点中，独立验收使用完整结果。

这避免同一份检索结果同时出现在正文、工具记录、上次候选和重规划反馈中而撑满窗口。
当前活跃工具交互组仍保持完整，真正超预算时由 Context System 明确停止。

### 6. Skill 给方法，程序做验收

应用加载场景专用 `skills/learning_plan/SKILL.md`，避免通用技能与未注册验收器偶然匹配。
Skill 规定读取档案、检索、引用、安排时间和修复的工作方式，工具权限继续取交集。
中间步骤允许证据摘要，最终叶子步骤必须返回任务定义的 JSON。
只有 `action=verify` 的候选产物才校验技能输出契约；`waiting_user` 和 `replan` 是控制决策，允许空产物。

程序独立检查：

- 存在唯一最终计划步骤，天数依次为 1、2、3。
- 三天主题互不重复，不与已学主题按去空白、大小写归一后的名称完全重合。
- 每天各活动分钟数之和等于档案限制，活动说明非空。
- 档案引用 ID、版本匹配；文档仍属于当前授权知识库且当前版本有效。
- 引用出现在本步或依赖步骤的实际工具结果中，quote 至少 8 字符且逐字存在于原文，片段提及当天主题。

这些检查覆盖结构、时间、进度和来源真实性；不等同于完整语义蕴含证明或教学质量评审。
名称相近但不完全相同的主题是否重复，当前也未做语义判重。

### 7. 身份、模式、恢复和资源边界

数据按 `data-dir / offline或live / 用户ID哈希` 隔离；显式 `demo` 命令再增加外层 `demo/`，不污染正常档案和知识库。
CLI 的 `--user-id` 是本地可信宿主参数；接入服务时应从登录身份绑定，不能当成外部鉴权机制。
任务状态、租约、计数和取消请求复用 `SQLiteCheckpointStore`。状态和取消命令直接打开检查点，不初始化模型或向量库。
取消是协作式的，在 Runtime 操作边界生效；不能强制中断正在执行的同步 SDK 调用。
已完成任务恢复直接返回历史结果，不重新执行模型，也不重新验证后来变更的资料；新需求应创建新任务。

本门面同步运行；Memory/RAG 的 SQLite 连接在创建线程使用。后台执行应在执行线程创建独立应用，
状态和取消接口可以跨线程使用。启用 Qdrant 本地模式时，同一向量目录由一个进程持有；并发服务需集中管理索引。

## 三、类、函数和对外接口

| 入口 | 职责 | 主要接口 |
| --- | --- | --- |
| `factory.create_application` | 统一组装并拥有依赖 | data_dir、user_id、live、config_path、semantic；支持注入 model/events |
| `service.AgentApplication` | 用户、会话、任务生命周期门面 | remember_profile、ingest、submit、run、resume、status、cancel、close |
| `learning.LearningProfile` | 已确认的学习档案 | completed_topics、daily_minutes |
| `learning.create_learning_task` | 固定任务要求、档案版本、预算和截止时间 | 返回现有 TaskSpec |
| `learning.LearningContext` | 精确召回必需档案，补充相关记忆 | recall_for_execution |
| `learning.learning_result_context` | 生成模型可读的有界产物投影 | 输入原始 StepResult，返回预览和来源 |
| `learning.create_learning_verifier` | 注册步骤与整体验收 | learning_step_valid、learning_task_complete |
| `demo.LearningDemonstrationModel` | 离线脚本响应，无真实模型推理 | respond；使用实际返回的片段和档案 |

`run()` 创建新任务；`submit()` 仅持久化待执行任务；`resume(run_id)` 继续该任务。
相同 `session_id` 可以关联多个新任务，但不会把旧任务改造成下一轮聊天，也不会自动把整个会话塞入上下文。

## 四、从哪里开始读代码

1. 从 `cli.py:execute()` 看一次命令的入口。
2. 看 `factory.py:create_application()`，先理清对象怎样创建和注入。
3. 看 `service.py:submit()/resume()`，理解任务如何固定、保存和交给 Runtime。
4. 看 `learning.py` 的任务契约、档案召回、有界投影和验收器。
5. 进入 `runtime/agent.py` 和 `runtime/execution.py`，跟踪 Plan、Build、Verify、Fix/Replan。
6. 对照 `tests/test_application.py`，观察真实组件成功、失败、修复和恢复的行为。

想查看每轮实际传入、传出内容，可以在 Python 中读取返回状态的 `history`，
筛选 `model_request`、`model_response`、`function_call_output` 等记录；`context_snapshot` 说明本轮选入和排除了什么。
`--trace` 提供较短的阶段、工具与验收事件，原始正文不会默认写进 JSONL 事件日志。

## 五、运行与配置

默认离线演示不读取 API 配置，不下载模型；脚本模型有明确标记，其他组件实际执行：

```bash
.venv/bin/python -m full_agent demo --trace
```

真实模式共用根目录 `config.json` 的 model、base_url、key 和可选 context/memory/rag 配置，不改写配置文件。
应用为了隔离数据，将 memory/rag 的数据库和向量路径统一定位到应用数据目录，模型缓存等设置仍复用配置。
`--semantic` 显式控制本应用是否使用本地 BGE/Qdrant，默认使用 SQLite 关键词检索。

使用自己的档案和资料：

```bash
.venv/bin/python -m full_agent profile --live --user-id learner --completed-topic 工具调用 --daily-minutes 60
.venv/bin/python -m full_agent ingest --live --user-id learner ./notes/memory.md ./notes/planning.md ./notes/rag.md
.venv/bin/python -m full_agent run --live --user-id learner --session-id study-001 --trace
.venv/bin/python -m full_agent status <run_id> --live --user-id learner
.venv/bin/python -m full_agent cancel <run_id> --live --user-id learner
.venv/bin/python -m full_agent resume <run_id> --live --user-id learner --trace
```

也可以显式运行带示例档案和资料的真实模型场景：

```bash
.venv/bin/python -m full_agent demo --live --trace
```

`demo` 的查询状态/恢复需添加 `--data-dir full_agent/data/application/demo`。
CLI 会在执行前打印数据目录和 run_id，`--submit-only` 可以只创建待执行任务。
首次启用 `--semantic` 前按 Memory/RAG 文档准备本地模型，在同一资料库上保持切分与索引配置一致；
从关键词模式切换向量模式应使用另一个 `--data-dir` 并重新入库。
真实 API 请求和默认离线演示分开，真实模式可能产生模型服务费用。

Python 入口使用完毕后关闭资源：

```python
from full_agent.application.factory import create_application
from full_agent.application.learning import LearningProfile

with create_application(user_id="learner", live=True) as app:
    app.remember_profile(LearningProfile(("工具调用",), 60))
    app.ingest("./notes/agent.md")
    state = app.run(session_id="study-001")
    print(state.status.value, state.final_answer)
```

## 六、验证

新增 28 项应用测试覆盖贯穿执行、真实本地 BGE/Qdrant、Fix、Replan、档案版本、时间、引用、依赖、
预算、取消、重启恢复、跨用户和模式隔离，以及 CLI 和权限边界。生成模型使用明确脚本或注入替身，
不在自动测试中请求收费生成 API。

```bash
.venv/bin/python -m unittest full_agent.tests.test_application -v
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v
.venv/bin/python -m compileall -q full_agent
```

## 七、多 Agent 场景

`application.team.create_team_application()` 在既有 Team System 上再提供应用门面，固定 DAG 为：

```text
Coordinator -> research Worker -> 已验证研究产物 -> planner Worker -> 最终计划
       |              |                         |                  |
       +-- Router / SQLite MessageBus ---------+------------------+
```

Research Worker 只获得只读知识库检索工具。它先由自己的 PlanningService 生成研究步骤，执行 RAG 工具，
再由本 Worker 的 `create_research_verifier()` 确认证据确实来自成功工具结果且仍属于当前有效文档版本。
通过后，Team MessageBus 保存不可变 artifact、hash 与 correlation 消息。
Planner Worker 才被 Coordinator 解锁；它运行独立 PlanningService、MemoryContext、Skill 和 Runtime，
使用受限 `read_team_artifact` 工具读取来源，并用 Calculator 核对每日分钟数。
自己的 `create_team_plan_verifier()` 检查任务固定的档案版本、计算结果、计划 schema、每日时间以及原文引文。
Worker 完整模型对话和检查点互相隔离，只通过已验收 artifact 分享数据。

团队应用对外入口 `TeamApplication` 提供 `submit/run/status/cancel/resume/close`。
`resume` 只恢复未完成的固定 DAG，保留 Router、MessageBus、Worker Runtime 的原 run_id、预算、团队截止时间和已完成结果。
每次 Worker 投递在它自己的执行线程创建独立数据库、索引和模型客户端；`WorkerRunner` 在投递完成后调用 `Agent.close_resources`。
真实配置在 Worker 创建模型前读取并校验；构造 Team app 和查看/取消已有任务不发送模型请求。
父任务中的模型调用数和工具调用数在 Research 与 Planner Worker 间拆分，TeamPolicy 只允许同等或更小的总额度；
团队绝对截止时间覆盖所有步骤，排队、恢复都不能重置该预算。

示例命令：

```bash
.venv/bin/python -m full_agent team-demo --trace
.venv/bin/python -m full_agent team-demo --live --trace
```

真实模型使用单独命令；首次真实模型或知识库不可用时，应先准备根目录配置、用户档案与资料：

```bash
.venv/bin/python -m full_agent profile --live --user-id learner --completed-topic 工具调用 --daily-minutes 60
.venv/bin/python -m full_agent ingest --live --user-id learner ./notes/memory.md ./notes/planning.md ./notes/rag.md
.venv/bin/python -m full_agent team-run --live --user-id learner --session-id team-study-001 --trace
.venv/bin/python -m full_agent team-status <team_id> --live --user-id learner
.venv/bin/python -m full_agent team-cancel <team_id> --live --user-id learner
.venv/bin/python -m full_agent team-resume <team_id> --live --user-id learner --trace
```

多 Agent 应用默认把任务按“研究 → 计划”拆成固定 DAG；拆解逻辑暂由应用代码定义，Worker 内部步骤由模型规划。
当前多 Worker 的本地 RAG 使用 SQLite 关键词召回；不开放 `--semantic`，避免独立 Worker 并发持有同一 Qdrant 本地目录。
如需向量检索，应先实现宿主统一索引服务或单 Worker 串行索引调度。
Team 完成返回的计划仍与单 Agent 使用相同程序验收契约。自动任务分解、动态团队重规划、Worker 远程发现和点对点对话仍未实现。

多 Agent 实现详解：[`team.py`](team.py)、[`team_learning.py`](team_learning.py)、[`team_demo.py`](team_demo.py)、
[`team_skills/learning_plan/SKILL.md`](team_skills/learning_plan/SKILL.md)；从 CLI 测试和 `tests/test_team_application.py` 跟踪每轮输入与输出。


`team-demo` 的状态与恢复需要使用同一个示例数据根目录：

```bash
.venv/bin/python -m full_agent team-status <team_id> --data-dir full_agent/data/application/team-demo
.venv/bin/python -m full_agent team-resume <team_id> --data-dir full_agent/data/application/team-demo --trace
```

`team-run` 与 `run` 共用正常档案和知识库；`demo/`、`team-demo/` 是两套明确隔离的示例数据。
状态和取消命令只打开团队数据库，不创建模型或 RAG 连接。团队尚未成功时 `answer` 为 null，
具体错误通过每个 task 的 status/reason 和独立 Runtime 检查点追踪。

默认团队总模型调用预算 24 次、工具调用预算 24 次、时间 360 秒，调用额度均分给两个 Worker。
可通过 Python 入口提供更严格的 `RunLimits`、`TeamPolicy`；两者取更小上限，若各 Worker 预留之和超过总预算则拒绝提交。
当前团队 deadline 终止沿用 Team System 的 cancelled 状态；Worker 自身调用额度耗尽为 exhausted，均不会返回成功计划。
研究产物限制 5500 字符，允许 3~12 条完整原文片段，保证下游可以用一次 6000 字符读取获得完整 JSON。
更大研究集需要后续增加分页 JSON 组装，当前会明确验收失败并要求筛选较短的完整原文，不能截断冒充完整证据。

验证新增 23 项团队应用测试，覆盖实际 Router 和消息相关性、独立上下文、依赖读取、修复、断点恢复、
失败阻塞、档案与文档版本、预算、取消、线程内资源回收及真实模型客户端配置接线。生成模型在测试中使用替身，未请求付费生成 API。

```bash
.venv/bin/python -m unittest full_agent.tests.test_team_application -v
```

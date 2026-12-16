# Team System 整体设计说明

## 一、这个系统做什么

Team System 将一个任务拆成多个有依赖关系的子任务，路由给符合能力要求的 Worker，
通过持久消息传递任务和结果。每个 Worker 使用现有 Agent Runtime 完成 Plan / Build / Verify / Fix。
上游通过独立验收后，下游才能读取其产物并执行。

第一版采用宿主提交任务 DAG、程序 Coordinator 调度、静态 Worker 登记和专用收件箱。
Coordinator 本身按规则运行；子任务中的规划和执行可以使用真实模型。
新增包不读取根配置，真实模型由入口读取根 config.json 并注入 Worker factory。

```mermaid
flowchart TD
    Host[宿主提交 AgentTask DAG] --> Coordinator[TeamCoordinator]
    Coordinator --> Router[AgentRouter]
    Registry[AgentRegistry 能力登记] --> Router
    Router -->|原子选择、占位、入队| Bus[SQLiteMessageBus]
    Bus -->|claim 和租约| Runner[WorkerRunner]
    Runner --> Runtime[独立 Agent Runtime]
    Runtime --> Tools[受限工具 / Skill / Memory / RAG]
    Runtime --> Verify[独立 VerificationRegistry]
    Verify -->|验收通过的输出| Artifacts[不可变产物]
    Artifacts --> Bus
    Bus -->|task.result 关联请求| Coordinator
    Coordinator -->|解锁后续依赖| Router
```

贯穿示例有三个子任务。sum Worker 用计算器求 12+8，product Worker 求 7×6，二者并行。
combine Worker 等待两者完成，读取两份真实产物，再用计算器求 20+42，验收得到 62。

应用层已提供更完整的学习计划场景：`python3 -m full_agent team-demo --trace`。
它将现有档案、RAG、Skill、上下文、规划、工具、独立验收与团队恢复接通：研究 Worker 先检索并验证证据，
计划 Worker 再通过受限产物读取工具获取研究结果、读取用户记忆并生成三天计划。
详见 [Agent Application：多 Agent 场景](../application/README.md#七多-agent-场景)。

## 二、实现思路与技术要点

### 1. 能力登记和路由

宿主创建 AgentDescriptor，显式登记 agent_id、role、capabilities、tool_names、permissions 和 max_concurrency。
capabilities 表示应用约定的领域能力，tool_names 表示实际工具，两者分开。
领域能力由开发者登记和测试保证；WorkerRunner 还会检查登记的工具是否真的接入执行器。

AgentTask 声明需要的角色和能力、允许工具及权限、依赖、TaskSpec 和 RunLimits。
Router 先进行集合匹配，再按当前占用数量 / 并发上限排序，同分按 agent_id 排序。
筛选与排序均在程序内执行。返回的 route 保留被排除 Worker 的具体原因。

```text
角色相同
required_capabilities ⊆ Worker.capabilities
allowed_tools ⊆ Worker.tool_names
allowed_permissions ⊆ Worker.permissions
队列中与运行中的占用数量 < Worker.max_concurrency
```

权限作为授权上限匹配。一个登记了写权限的 Worker 可以接收只读任务，
前提是同时支持 read_only；本次实际执行器只保留任务授予的工具与权限。

Router 在 SQLite BEGIN IMMEDIATE 事务中读取占用、选择 Worker、更新任务状态并发布消息。
多个 Coordinator 同时路由也不会超卖容量。queued 和 leased 都占用并发名额。
同一数据库中带 write/destructive 权限的任务保守串行，读任务可以有限并行。
排队时容量不足的任务保留 pending，由下一次 tick 再尝试。

### 2. MessageBus 怎样投递

任务消息包含 message_id、team_id、task_id、sender、recipient、kind、payload 和租约字段。
recipient 是 Router 已选定的 agent_id。WorkerRunner 通过 claim(agent_id, team_id) 领取自己的消息。
事务把 queued 改为 leased，并分配新的随机 lease_token、到期时间和 attempt。

```text
Coordinator.tick
  -> Router.dispatch
  -> publish_request，在同一事务入队
  -> WorkerRunner.run_one
  -> claim，领取 task.request
  -> 执行独立 Runtime
  -> complete，保存产物和 task.result
  -> Coordinator 解锁下游任务
```

结果消息的 correlation_id 指向原请求 message_id，支持乱序返回。
complete 在同一个事务里保存不可变产物、更新任务状态、结束请求并生成结果消息。
同一 owner 的重复 complete 回调不会重复写产物或回信。
过期 owner 的 complete、renew 和检查点保存都会被拒绝。

### 3. 两层租约与恢复

MessageBus 租约负责消息由谁领取。Runtime 租约负责同一 run_id 当前由谁执行。
每个子任务提交时就固定 run_id，重投递继续使用同一检查点。
消息心跳线程负责续租，Runtime 操作边界还会检查消息所有权和团队取消状态。

租约过期后，消息在 max_deliveries 范围内重新排队；达到上限则生成失败结果。
Runtime 仍被旧执行者持有时，新 Worker 释放本次领取，等待其安全退出。
完成的 Runtime 检查点可以重新发布回信，模型和工具不会因此再执行。
未结束任务由 Agent.resume() 恢复，保留已验证步骤、计数和副作用记录。
存在结果不明的非幂等工具时，沿用 side_effect_uncertain 失败策略。

Worker 的执行截止时间第一次领取时固定，重新领取不会重新获得整段执行时间。
团队截止时间持久化保存，恢复也不会延长。取消为协作式取消，
已开始的同步 handler 会在返回后的操作边界停止，外部副作用需要原有审批和幂等策略。

### 4. 上下文与数据归属

每个 Worker 使用独立 ExecutionContext、AgentState 和模型对话历史。
user_id 继承可信团队入口，session_id 与 run_id 使用该子任务固定的 run_id。
同一用户可召回原有长期记忆，子任务过程记录彼此隔离。
工厂负责创建独立模型、Memory、Context、Skill 等依赖；使用 Qdrant 本地模式时，
应由宿主统一提供索引访问服务，避免多进程直接打开同一索引目录。
Worker factory 可在返回的 Agent 上提供 `close_resources()`，Runner 在投递完成、失败或取消后于执行线程调用它。
该回调应只关闭该次 factory 拥有的资源，不能关闭共享的事件后端或其他 Worker 的连接。

DependencyContext 只提供直接依赖且已完成的产物。预览总正文由 dependency_chars 限制，
各依赖平分预览额度，同时携带完整 artifact_id、内容 hash、总长度和分页工具名。
引用与预览作为必需 ContextItem，继续交给现有 ContextSystem 计数和校验。
必需资料超预算会停止，原产物仍可按引用取回。

read_team_artifact 只允许当前子任务读取直接依赖的 artifact_id，每次最多 6000 字符。
所有跨 Worker 内容按 external_data 注入，不能改写系统规则。
产物写入新 ID 并记录 SHA-256，读取时校验团队归属及内容摘要，已有产物不原地修改。
result 消息只携带最多 1000 字符摘要、产物引用和实际用量，完整工具历史保留于 Runtime 检查点。

### 5. 预算、验收和可观测性

提交时检查 DAG 无环、依赖存在、ID 唯一及有合格 Worker。
每个子任务拥有完整 RunLimits，模型和工具调用预留之和必须在 TeamPolicy 上限内。
重试使用原检查点计数，不能通过重新领取重置预算。
当前团队预算限制调用次数和时间；token 的输入输出预算继续由每轮 ContextSystem 管理。

只有 Runtime 独立验收完成的输出才由 WorkerRunner 发布为成功产物。
失败、取消、预算耗尽或等待用户的任务会阻塞其下游，其他无依赖任务可以继续。
团队 completed 表示所有节点都已通过各自验收。需要检查整体要求时，
宿主应提供依赖所有必要产物的最终汇总/验收节点，并为它注册整体验收规则。

TeamEventSink 将 team_run_id、task_id、agent_id 和 message_id 附加到原 Runtime 事件。
team.routed 的 span_id 使用请求消息 ID，Worker 根 span 通过 parent_span_id 关联该消息。
Coordinator 的 team.submitted、team.routed、team.cancelled 事件可以按团队 run_id 查询，
Worker 事件仍按自己的 run_id 查询，再用 payload 中的团队 ID 汇总。

## 三、各个类与对外接口

| 文件 / 类 | 作用 | 阅读时关注 |
| --- | --- | --- |
| models.py / AgentDescriptor | Worker 能力、工具、权限和并发登记 | 权限与能力都是宿主配置 |
| models.py / AgentTask、TeamPolicy | 子任务契约、依赖和团队预算 | TaskSpec 固定验收要求 |
| registry.py / AgentRegistry | 保存描述符与独立 Agent factory | register、get、descriptors |
| router.py / AgentRouter | 硬条件匹配、负载排序、事务占位 | mismatch、compatible、dispatch |
| store.py / SQLiteTeamStore | 团队、子任务、消息和产物存储 | transaction、team、tasks、artifact |
| bus.py / SQLiteMessageBus | 收件箱、领取、续租、去重和回信 | claim、renew、complete、results |
| context.py / DependencyContext | 依赖预览、引用和受限读取 | items、read |
| worker.py / WorkerRunner | 领取消息，配置隔离 Agent 并恢复运行 | run_one、_configure |
| worker.py / DeliveryCheckpointStore | 结合 Runtime 与消息所有权 | save_checked、is_cancel_requested |
| coordinator.py / TeamCoordinator | DAG 推进、并发驱动、状态和取消 | submit、tick、run、resume、status、cancel |
| factory.py / create_team_service | 统一组装存储、Router、Bus、Runner | 生产调用入口 |
| service.py | TeamService / MessageBus 协议 | 对外依赖边界 |
| __main__.py | 三 Worker 端到端演示 | example_registry、example_tasks、main |

## 四、从入口看对象怎样串起来

1. 入口登记 AgentDescriptor 和 factory。factory 返回带 ModelStepExecutor 和 VerificationRegistry 的独立 Agent。
2. create_team_service(directory, registry) 创建 SQLiteTeamStore、Bus、Router、Runner 和 Coordinator。
3. submit(tasks, user_id=..., session_id=...) 校验 DAG、能力和预算，保存固定任务与 run_id。
4. run(team_id) 不断 tick，Router 为就绪任务原子占位、发布消息，线程池驱动 Worker 领取。
5. WorkerRunner 收窄工具权限，附加依赖 ContextItem 和分页读取工具，创建专用检查点连接。
6. Agent.resume 运行子任务，现有 ContextSystem、ToolExecutor、Skill、Memory 和验证器继续生效。
7. Worker 将终态、实际计数和已验证文本交给 Bus，Bus 原子保存产物与结果消息。
8. Coordinator 再次 tick，根据任务事实解锁依赖或阻塞下游。重启后重新注册相同 Worker 工厂并 resume(team_id)。

最小调用可复用演示工厂来观察整个流程。

```python
from full_agent.team_system.__main__ import example_registry, example_tasks
from full_agent.team_system.factory import create_team_service

team = create_team_service("full_agent/data/team", example_registry())
try:
    team_id = team.submit(example_tasks(), user_id="learner", session_id="session-1")
    result = team.run(team_id)
    messages = team.bus.results(team_id)
finally:
    team.store.close()
```

## 五、运行与自测

```bash
# 离线脚本模型，实际执行工具、SQLite、并发、上下文和独立验收
python3 -m full_agent.team_system

# 显式使用根 config.json 的真实 Responses 模型
python3 -m full_agent.team_system --live

.venv/bin/python -m unittest full_agent.tests.test_team_system -v
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v
```

新增 26 项测试覆盖真实并行、DAG 解锁、能力筛选与排序、跨连接原子领取、跨团队容量、
消息幂等、旧租约拒绝、投递上限、Runtime 忙碌再排队、进程重开、成功检查点不重跑、
非幂等副作用保守恢复、权限扩大拒绝、运行中取消、依赖隔离和 hash 校验。
全工程 266 项测试包含 5 项真实本地 Embedding 集成测试，以及 23 项团队应用端到端测试。
真实付费生成模型由 --live 显式运行。

## 六、当前边界

- Worker 是可信宿主登记的本地实例，收件箱函数由应用内调用；对外网络服务需要宿主绑定认证身份。
- 当前 Coordinator 执行宿主提交的固定 DAG，未增加自动生成团队计划、动态重规划或 Worker 点对点聊天。
- 专用收件箱采用 SQLite，尚未接入 Redis/NATS 或远程 Worker 注册与健康检查。
- 一份团队记录上限 2 MiB，单个文本产物上限 1 MiB，尚未抽出大型二进制 ArtifactStore。
- 配额控制包含调用次数、并发和时间，尚未加入按供应商共享的 TPM/RPM 限速器。
- 产物由宿主任务 DAG 授权访问，shell 仍需原有 ToolApproval 和独立主机沙箱措施。
- 写任务在同一队列数据库范围内串行；其他队列或应用同时访问同一资源时，宿主仍需资源锁。
- Waiting-user 子任务会作为非成功终态阻塞下游，当前需宿主处理用户补充信息后提交新团队任务。
- 生命周期和查询入口均已接通，真实服务级性能、多机器故障注入及真实模型质量仍需专项验证。

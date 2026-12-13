# Runtime 持久化、恢复与可靠性

## 这个系统做什么

Runtime 把一次 Agent 任务的状态、执行位置和真实工具证据保存到检查点，使任务可以在进程重启后继续。
状态持久化与长期记忆职责不同：SQLite 工作记忆记录任务进展，检查点则必须足以恢复计划、尝试、验收和副作用判定。

```text
AgentState
   |
   +-> 版本化 JSON -> runtime_checkpoints
   +-> run_id 短租约 -> runtime_leases
   +-> 协作取消请求 -> runtime_cancel_requests
   |
   +-> 工具执行前保存 in_flight_tool
   +-> 工具返回后先保存 executed_calls，再允许记录/继续
```

## 架构要点

1. **显式序列化**：`serialization.py` 手工转换 Plan、StepResult、报告和工具结果，拒绝 pickle 和任意类加载。
2. **带版本状态**：当前 schema_version=1；未知版本、损坏 JSON 和缺失关键字段都会拒绝恢复。
3. **执行租约**：同一 run_id 只能有一个活动执行者；后台心跳定时续租，过期 owner 不能覆盖新检查点。
4. **副作用保守恢复**：执行前持久化工具意图。恢复时遇到状态未知的非幂等工具以 `side_effect_uncertain` 失败；幂等工具才允许重试。
5. **先留证据再继续**：工具正常返回后先写 `executed_calls`。即使后续事件或记录失败，也不会把同一个 call_id 再执行一次。
6. **已验证结果不重跑**：恢复保留 completed 步骤和验收产物；运行中/待验收步骤回到安全边界。
7. **有界检查点**：单份状态默认最多 16 MiB。超限明确失败，不静默截断历史或工具结果；大型产物后续应拆到 artifact/content store。
8. **协作式取消**：`RunControl.check()` 在每个操作边界读取持久化取消请求。它不能强制中断任意同步 Python handler，已开始的外部副作用仍可能完成。
9. **后台任务门面**：`BackgroundTaskService` 提供 submit/status/cancel/resume，依赖同一个持久化 store；生产环境应由 Agent factory 创建独立依赖实例。

## 核心类与接口

| 文件 / 类 | 作用 |
| --- | --- |
| `models.py` / `AgentState` | 版本化任务状态，包含 fixes、feedbacks、失败计数、工具意图和取消标记 |
| `serialization.py` | AgentState 的纯 JSON 转换与重建 |
| `sqlite_store.py` / `SQLiteCheckpointStore` | 检查点、租约、取消请求和多线程安全访问 |
| `leases.py` / `LeaseGuard` | 获取、心跳续租、丢失检测及释放 |
| `tasks.py` / `BackgroundTaskService` | 后台提交、查询、取消和恢复门面 |
| `agent.py` / `Agent.run()` | 只接受干净状态的新任务入口 |
| `agent.py` / `Agent.resume()` | 先取得租约，再加载非终态状态并恢复 |

最小用法：

```python
store = SQLiteCheckpointStore("full_agent/data/runtime.sqlite3")
services = AgentServices(planning, executor, verifier, checkpoints=store)
agent = Agent(services)

state = agent.run(AgentState(context, task))
restarted = Agent(services).resume(state.context.run_id)
```

`run()` 和 `resume()` 成功后都会自动释放租约。后台服务只调度任务，不替代 Runtime 的预算、验收和恢复语义。

## 对象如何串起来

1. `Agent.run()`/`resume()` 先取得 run_id 租约。
2. `RunControl` 在模型、工具、验证和阶段切换前检查时间、取消和租约。
3. 每次已提交状态通过 `_save()` 写入 store。
4. 工具执行前写 `in_flight_tool`；成功返回后写 `executed_calls`。
5. 检查点记录当前 PlanStep 状态、候选产物和验证报告。
6. 进程重启后 `resume()` 校验状态，保留已验证步骤，归一未完成步骤并继续。
7. 遇到未知的非幂等副作用时安全失败，不自动重放。

## 阅读顺序

1. `models.py`、`serialization.py`：状态里到底保存什么。
2. `sqlite_store.py`、`leases.py`：检查点、租约及所有权检查。
3. `control.py`、`execution.py`：工具意图和结果在哪个时点落盘。
4. `agent.py`：run/resume、安全边界和失败终态。
5. `tasks.py`：后台服务如何使用同一恢复能力。

## 验证

```bash
.venv/bin/python -m unittest full_agent.tests.test_runtime -v
```

重点测试包括检查点重启一致性、已完成步骤不重跑、非幂等副作用拒绝重放、失效 owner 拒绝写入、状态版本/大小边界和协作取消。

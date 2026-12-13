# Observability 整体设计说明

## 1. 这个系统做什么

Observability 把 Agent 执行中的关键动作记录成可查询事件，让开发者能从一次任务追到计划、步骤、模型请求、上下文快照、工具执行和独立验收。它负责解释“程序执行时发生了什么”；记忆系统保存 Agent 后续可能使用的事实，上下文系统决定本轮模型实际看到的资料，检查点则服务于任务状态恢复。

当前模块提供统一事件模型、事件写入协议、进程内与 JSONL 存储、脱敏和按 ID 查询。它不调用模型，不控制工具，不自动聚合指标或生成图表。

## 2. 架构要点

### 2.1 事件和动作分开标识

- `event_id`：一条事件记录的唯一 ID。例如模型请求开始与结束是两条事件，因此有两个 `event_id`。
- `span_id`：一次动作的 ID。例如同一个模型请求的 `model.started` 和 `model.completed` 共用 `span_id`。
- `parent_span_id`：动作的上级。本次 Agent 运行有根 span；模型动作归属对应上下文快照 span。
- `run_id` / `session_id`：一次任务和所属会话的范围。
- `step_id` / `attempt_id`：计划步骤和该步骤的一次执行尝试。
- `call_id`：Responses API 返回的某次工具调用 ID，模型返回中的 `tool_call_ids` 会与工具事件的 `call_id` 对上。查询参数 `tool_id` 是 `call_id` 的易读别名；`tool_name` 则筛选工具类型，如 `read`。

### 2.2 记录可验证的执行事实

事件保存开始/结束时间、状态、耗时、公开接口返回的 usage、工具名与错误码、上下文快照 ID 和入选/排除资料 ID、验证规则及通过状态。默认不写模型请求正文、工具参数或结果正文；`capture_payload=True` 可显式保存这些正文。模块过滤结构化密钥字段，并去掉 reasoning 类型的内容，不把它作为执行追踪数据。

### 2.3 后端失败不能导致动作重放

Runtime 的事件出口是旁路：事件写入失败不会重试模型请求或工具操作。JSONL 后端按行追加，启动后可扫描查询；这是教学规模的简单持久化方式，查询为线性扫描。大量并发和高频查询时，可替换为带索引的数据库或追踪服务，实现同一 `EventSink` / `EventQuery` 协议。

### 2.4 内容采集是显式选项

`capture_payload` 默认关闭。打开后，日志会包含当时的模型请求/返回、工具参数/结果和任务文字；常见结构化凭据字段会被替换，超长字符串会截断，reasoning 内容会移除，过大的单条事件会退化为元数据记录。自由文本中的任意凭据无法可靠识别，因此只有在确实需要复现内容时才开启。默认元数据仍保留模型/工具调用关联、状态、token usage、耗时和上下文选择结果。

## 3. 类和接口

| 类型 | 作用 |
| --- | --- |
| `AgentEvent` (`core.models`) | 单条事件：ID、时间、运行范围、事件名、动作 span 和载荷 |
| `EventSink` (`service.py`) | 事件写入协议；Runtime 和 ToolExecutor 只依赖这个协议 |
| `EventQuery` (`service.py`) | 按事件、运行、会话、span、工具调用或工具名查询的协议 |
| `InMemoryEventStore` (`store.py`) | 有数量上限的进程内事件存储，适合测试和演示 |
| `JsonlEventStore` (`store.py`) | 追加写 JSONL 的持久化存储，支持进程重启后查询 |
| `FanoutEventSink` (`store.py`) | 将同一事件送往多个后端；后端故障不会阻止其余后端收到事件 |
| `redact()` (`redaction.py`) | 凭据字段过滤、长文本截断和 reasoning 字段移除 |
| `new_span_id()` (`ids.py`) | 生成动作关联 ID |

## 4. 一次运行如何串起来

```text
Agent
 ├─ agent.started / agent.phase / agent.finished
 ├─ plan.created / plan.replanned
 ├─ step.started / step.completed (step_id + attempt_id)
 ├─ RunControl
 │   ├─ context.snapshot (snapshot_id, 入选/排除 ID)
 │   └─ model.started / model.completed / model.failed (model span)
 ├─ ToolExecutor
 │   └─ tool.started / tool.completed / tool.failed (tool span + call_id)
 └─ verification.completed (规则 ID 与结果状态)
```

Agent 创建本次运行的根 span。RunControl 发出的阶段、计划、上下文、模型及验证事件都附带该根 span 作为父级；模型 span 以快照 span 为父级。工具执行器使用共享 `run_id` 和模型返回的 `call_id` 与前面的模型事件关联。开始和结束事件有不同的 `event_id`，但共享同一动作 `span_id`。

## 5. 最小使用示例

在入口创建一个 store，并将同一个对象注入 Agent 与工具执行器：

```python
from full_agent.observability import JsonlEventStore
from full_agent.tool_system.factory import create_readonly_executor

events = JsonlEventStore("full_agent/data/agent-events.jsonl")
tools = create_readonly_executor(registry, events=events)
services = AgentServices(planning, executor, verification, events=events)
agent = Agent(services)
state = agent.run(state)

# 一次运行的所有事件
trace = events.query(run_id=state.context.run_id)

# 某一个动作的开始与结束
        tool_events = events.query(span_id="span-id-from-tool-event")

# 用模型给出的工具调用 ID 追踪工具执行
call_events = events.query(call_id="call_from_model")
# 等价别名；筛选某种工具用 tool_name
read_events = events.query(tool_id="call_from_model", tool_name="read")

# 精确获取一条事件
event = events.query(event_id=trace[0].event_id)
```

需要保存模型输入/输出、工具参数/结果等正文时，显式创建 `JsonlEventStore(path, capture_payload=True)`。默认模式已经能查询运行阶段、动作关系、token usage、耗时、调用 ID 和上下文选择元数据。

同一进程内还可以用 `context_service.inspect(snapshot_id)` 读取上下文快照正文；默认快照存储有容量上限且不跨进程持久化。JSONL 模块记录快照 ID 与选择元数据，是否将模型请求正文写入 JSONL 由 `capture_payload` 决定。

## 6. 建议阅读顺序

1. `core/models.py`：先看 `AgentEvent` 的字段。
2. `observability/service.py`：看 Runtime 与后端之间的协议。
3. `observability/store.py`：看内存/JSONL 存储和查询条件。
4. `observability/redaction.py`：看默认保存边界。
5. `runtime/control.py`：看上下文快照和模型调用如何产生事件。
6. `runtime/agent.py`、`tool_system/executor.py`：看阶段、步骤、验证和工具事件如何接入。

## 7. 当前边界

- JSONL 查询按行扫描，不适合大量历史事件的高并发检索；当前没有后台指标聚合、UI 或告警。
- JSONL 写入锁只保护同一 Python store 对象的线程并发；多进程同时写同一文件时应换用数据库。
- 跨进程上下文快照和 Runtime 恢复状态仍由相应存储系统负责，本模块只记录其 ID 与执行事件。
- 事件只记录模型 API 明确返回的信息；不会记录或推测模型未公开的内部推理。

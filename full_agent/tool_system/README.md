# Tool System 整体设计说明

## 一、Tool System 是做什么的

Tool System 是 Agent 中负责**管理工具和执行工具调用**的独立模块。它把模型提出的调用请求，转换成一次本地函数执行，再把结果整理成统一格式，交给上层 Agent。

例如用户问“12 加 8 等于多少”，模型可以请求调用 `calculate`。Tool System 找到对应函数，检查参数和权限，计算出 20，再返回结果。之后由 Agent 把结果交回模型，生成回答。

它对外提供三项能力：

- **注册工具**：告诉系统有哪些工具、每个工具由哪个函数实现。
- **提供工具说明**：列出当前允许模型使用的工具，供 Agent 发送给模型。
- **执行工具调用**：接收工具名和参数，执行后返回成功数据或失败原因。

请求模型、保存对话、规划任务和决定是否继续循环，由 Agent 的其他模块负责。当前 Tool System 使用同步执行方式。

## 二、实现思路：架构上的技术要点

这一层设计需要考虑：模型产生的请求能否信任、工具允许做什么、失败怎样处理，以及如何接入不同工具。当前实现主要做了以下技术设计。

### 1. 权限管理：默认拒绝，展示和执行都检查

模型可以提出调用请求，是否执行由程序控制。`ToolPolicy` 同时检查**工具名允许列表**和**权限类别**，类别分为 `read_only`、`write`、`destructive`。默认工具名列表为空，因此新注册的工具不会自动获得执行权限。

权限检查有两个位置：`list_specs()` 过滤模型可见的工具，`execute()` 在调用函数前再次检查。即使模型构造了未展示工具的调用，也不能绕过执行检查。当前策略作用于执行器实例，尚未按用户、文件路径等资源细分权限。

### 2. 参数校验：把模型输出当作外部输入

工具参数采用 **JSON Schema** 定义契约。注册时检查 Schema 是否有效、参数是否与 Python 函数签名一致；执行时先解析原始 JSON，再检查字段、必填项、类型和取值范围。

实现上要求顶层禁止额外字段，拒绝重复 JSON 字段、非有限数字和 Schema 引用；不会把字符串 `"12"` 自动转换成数字 `12`。这让错误在进入业务函数之前暴露，也避免 Schema 引用触发隐式的外部资源读取。除零等业务条件仍由 handler 检查。

### 3. 工具注册：受控查找，定义错误尽早失败

`ToolRegistry` 用内存字典保存“工具名 → `RegisteredTool(spec, handler)`”。工具名必须唯一，Schema 和函数签名在注册时校验，配置错误直接抛出 `ToolDefinitionError`，避免运行任务后才发现工具不可用。

注册、查找和列出说明时都对 `ToolSpec` 做深拷贝，防止调用方修改嵌套 Schema，意外改变已注册的定义。执行时只查找开发者注册的函数，不使用 `eval` 执行模型生成的代码。

### 4. 统一执行入口：集中控制流程，业务工具保持独立

`ToolExecutor` 统一组织“查找 → 校验参数 → 检查权限 → 执行 → 校验输出 → 包装结果”。每个 handler 只接收业务参数、返回业务数据，无需重复实现权限、计时和错误包装。

执行器通过构造参数接收 Registry、Policy 和事件接收器；`ToolService` 用 Protocol 约定对外接口。这样可以在保持调用接口的前提下扩展执行实现，新增同类同步工具通常只需定义、注册和授权。

### 5. 错误分层：区分配置错误、业务失败和意外异常

注册配置错误直接抛异常；调用过程中的已知失败用 `ToolFailure` 表达，再转成包含 `error_code`、错误信息和 `retryable` 的 `ToolResult`。上层 Agent 可以根据结构化结果决定修正参数、换工具或结束任务。

未预料异常统一返回通用 `EXECUTION_ERROR`，详细堆栈留在本地诊断日志，不直接交给模型。错误信息的边界也需要明确：handler 主动抛出的 `ToolFailure` 信息会回传，因此应由工具开发者控制内容。

### 6. 资源与副作用控制：限制载荷，明确执行能力

输入参数和 handler 返回数据默认分别限制为 **64 KiB**，输出必须能序列化为有限 JSON。这控制了调用载荷大小，但不是完整的模型 token 预算管理，也不限制 handler 执行期间的内存和 CPU 使用。

当前同步执行器不自动重试、不并发调用；`idempotent` 和 `retryable` 仅提供信息。工具已执行但输出超限时返回 `OUTPUT_TOO_LARGE`，避免盲目重试造成重复写入等副作用。当前没有进程沙箱或强制中断能力，因此非空 `timeout_seconds` 会被拒绝；网络或子进程工具需在自身实现中设置实际超时。

### 7. 协议隔离与调用关联：内部对象保持稳定

`adapters.py` 将 Responses API 格式转换为内部的 `ToolSpec`、`ToolCall` 和 `ToolResult`。模型接口的字段处理集中在适配层，业务函数无需依赖 OpenAI SDK；以后接入其他协议时，可以另写适配器复用内部执行流程。

`call_id` 从调用请求原样保留到返回项，用于关联结果与原始调用。它只是关联标识，当前不用于去重；同一个调用被重复提交，仍可能再次执行。

### 8. 可观测性：能追踪执行，也避免日志影响业务

执行器通过事件接口发出 `tool.started`、`tool.completed` 或 `tool.failed`，用 `run_id` 和 `call_id` 关联一次任务与具体调用，并记录工具名、状态、错误码和耗时。事件载荷不包含参数和返回数据。

事件后端失败时只记录警告，不重新执行工具。这样日志系统故障不会导致真实动作重放。当前提供的是可接入的事件机制，尚未实现持久化审计系统。

## 三、各个类分别负责什么

### 核心类

| 类 | 位置 | 作用 |
| --- | --- | --- |
| `ToolSpec` | `models.py` | 工具说明书：描述名称、用途、参数 Schema 和权限类别。 |
| `ToolCall` | `models.py` | 一次调用请求：保存 `call_id`、工具名和原始 JSON 参数字符串。 |
| `ToolResult` | `models.py` | 一次调用的结果：保存成功状态、业务数据或错误信息，以及耗时。 |
| `RegisteredTool` | `registry.py` | 将一个 `ToolSpec` 和一个 handler 绑定成完整的已注册工具。 |
| `ToolRegistry` | `registry.py` | 工具仓库：注册时检查定义和重名，运行时按名称查找 `RegisteredTool`。 |
| `ToolPolicy` | `policy.py` | 权限策略：通过工具名允许列表和权限类别，控制工具是否可见、是否允许执行。 |
| `ToolExecutor` | `executor.py` | 对外主入口：持有 Registry 和 Policy，组织一次工具调用的完整过程。 |
| `ToolService` | `service.py` | 接口约定：声明注册、列出说明和执行三项能力，供调用方及未来替代实现遵循。它本身不执行工具。 |

上层 Agent 主要使用 `ToolExecutor` 的三个接口：

| 接口 | 输入 | 输出 |
| --- | --- | --- |
| `register(spec, handler)` | 工具说明和业务函数 | 无；定义不合法时抛异常。 |
| `list_specs()` | 无 | 当前策略允许使用的 `ToolSpec` 列表。 |
| `execute(call, context)` | 调用请求和执行上下文 | 统一的 `ToolResult`。 |

`context` 使用公共模块的 `ExecutionContext`，包含用户、会话和本次运行的 ID；当前执行器主要用它关联执行事件。

`errors.py` 中还有两个异常类：`ToolDefinitionError` 表示注册配置错误；`ToolFailure` 表示可解释的调用失败，例如除零，由执行器转换成失败的 `ToolResult`。

### 配合这些类工作的函数

不是每个职责都需要一个类，下面两组辅助函数参与执行流程：

| 位置 | 函数 | 作用 |
| --- | --- | --- |
| `validation.py` | `validate_definition()`、`parse_arguments()` | 前者在注册时校验工具定义和函数签名；后者在执行时解析 JSON 并按 Schema 校验参数。 |
| `adapters.py` | `to_responses_tool()`、`from_responses_call()`、`to_responses_output()` | 分别转换工具说明、模型调用请求和工具执行结果。 |

具体工具也是普通函数，例如 `builtin/calculator.py` 的 `calculate()`。它接收校验后的参数，返回计算结果，遇到除零等业务问题时抛出 `ToolFailure`。

## 四、这些对象怎样交互串起来

### 1. 启动时：把工具装进系统

开发者创建 `ToolExecutor`，配置 `ToolPolicy`，然后调用 `register(spec, handler)`。Executor 将注册工作交给 Registry；Registry 校验定义后，把说明和函数封装为 `RegisteredTool` 保存起来。

```text
ToolSpec + handler
    -> ToolExecutor.register()
    -> ToolRegistry.register()
    -> validate_definition()
    -> 按工具名保存 RegisteredTool(spec, handler)
```

**注意：注册表示“系统知道这个工具”，授权表示“当前允许使用这个工具”。两者都满足才能执行。**

### 2. 任务中：把工具说明提供给模型

Agent 调用 `executor.list_specs()`。Executor 从 Registry 取得说明，再用 Policy 过滤；Agent 将这些说明经 `to_responses_tool()` 转换后发送给模型。

模型只需知道工具的用途和参数格式，实际的 handler 始终留在本地程序中。

### 3. 模型提出调用后：执行并返回结果

下面用一次 `calculate(operation="add", a=12, b=8)` 串起完整过程：

```text
模型返回工具调用项
    |
    v
from_responses_call() -> ToolCall
    |
    v
ToolExecutor.execute(call, context)
    -> Registry.get("calculate")：取得 RegisteredTool
    -> parse_arguments()：将 JSON 字符串校验为参数字典
    -> Policy.check()：确认当前允许执行
    -> handler(**arguments)：调用 calculate，得到 {"result": 20}
    -> 检查结果能否序列化、大小是否超限
    -> 包装为 ToolResult
    |
    v
to_responses_output() -> 工具结果项
    |
    v
Agent 把结果交回模型，继续调用或生成回答
```

`call_id` 会从 `ToolCall` 保留到 `ToolResult` 和回传结果项中，用来对应原来的调用。执行过程中还可以通过事件接口记录开始、结束或失败。

如果参数不合法、权限不允许或业务执行失败，Executor 会返回失败的 `ToolResult`；上层仍然能沿同一条结果回传路径处理。工具系统当前不自动重试，也不提供强制中断普通 Python 函数的能力。

想对照代码看一遍，可以从 `__main__.py` 的 `main()` 进入，它将注册、说明转换、执行和结果转换串在一起。运行 `python3 -m full_agent.tool_system` 可查看离线演示；演示用模拟调用替代模型请求。

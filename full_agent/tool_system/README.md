# Tool System 整体设计说明

## 一、Tool System 是做什么的

Tool System 是 Agent 中负责**管理工具和执行工具调用**的独立模块。它把模型提出的调用请求，转换成一次本地函数执行，再把结果整理成统一格式，交给上层 Agent。

例如用户问“12 加 8 等于多少”，模型可以请求调用 `calculate`。Tool System 找到对应函数，检查参数和权限，计算出 20，再返回结果。之后由 Agent 把结果交回模型，生成回答。

它对外提供三项能力：

- **注册工具**：告诉系统有哪些工具、每个工具由哪个函数实现。
- **提供工具说明**：列出当前允许模型使用的工具，供 Agent 发送给模型。
- **执行工具调用**：接收工具名和参数，执行后返回成功数据或失败原因。

请求模型、保存对话、规划任务和决定是否继续循环，由 Agent 的其他模块负责。当前 Tool System 使用同步执行方式。

### 当前内置工具

| 工具 | 权限类别 | 主要输入 | 返回内容 |
| --- | --- | --- | --- |
| `calculate` | `read_only` | `operation`、`a`、`b` | 计算结果。 |
| `read` | `read_only` | `path`、可选 `offset`/`max_bytes` | UTF-8 文本、截断标记及下一次读取的字节偏移。 |
| `write` | `write` | `path`、`content`、可选 `overwrite` | 相对路径和实际写入字节数；默认拒绝覆盖。 |
| `fetch` | `read_only` | `url` | 最终 URL、网页标题、正文及截断标记。 |
| `web_search` | `read_only` | `query`、可选 `max_results` | Tavily 搜索结果的标题、完整 URL 和摘要，最多 5 条。 |
| `shell` | `destructive` | `command`、可选 `cwd`/`timeout_seconds` | 退出码、标准输出、标准错误及各自的截断标记。 |

只读工厂会公开 `calculate`、`read`、`fetch` 和 `web_search`；`read_only` 表示工具约定的访问类别，不代表没有网络流量或服务费用。`web_search` 没有配置密钥时返回 `TOOL_NOT_CONFIGURED`，不会发送搜索请求。

## 二、实现思路：架构上的技术要点

这一层设计需要考虑：模型产生的请求能否信任、工具允许做什么、失败怎样处理，以及如何接入不同工具。当前实现主要做了以下技术设计。

### 1. 权限管理：默认拒绝，展示和执行都检查

模型可以提出调用请求，是否执行由程序控制。`ToolPolicy` 同时检查**工具名允许列表**和**权限类别**，类别分为 `read_only`、`write`、`destructive`。默认工具名列表为空，因此新注册的工具不会自动获得执行权限。

常用只读场景通过 `create_readonly_executor(registry)` 显式授权：从注册表筛选创建时已有的全部 `read_only` 工具，生成工具名允许列表。这样新增只读工具只需注册一次，不必再维护一份授权名称。该名单是创建时的快照，后续注册不会扩大已有执行器的权限；要纳入新工具，需要重新创建执行器。若任务只允许使用部分只读工具，仍应显式配置更窄的 `ToolPolicy`。权限类别来自开发者的工具定义，工厂不会检查函数内部是否真的只读。

权限检查有两个位置：`list_specs()` 过滤模型可见的工具，`execute()` 在调用函数前再次检查。即使模型构造了未展示工具的调用，也不能绕过执行检查。当前策略作用于执行器实例，尚未按用户授权；文件工具自身另外检查工作目录和受保护路径。

对已经通过权限检查的敏感工具，还可以在执行器上注入 `ToolApproval`。
批准发生在参数校验和 Policy 检查之后、handler 调用之前；`write`/`destructive` 默认需要批准。
拒绝结果使用 `APPROVAL_DENIED` 返回给 Runtime，可以进入模型上下文和审计事件，业务函数不会执行。
批准器可以结合可信 ExecutionContext、工具定义和已校验参数做决定；它本身不负责登录认证。

### 2. 参数校验：把模型输出当作外部输入

工具参数采用 **JSON Schema** 定义契约。注册时检查 Schema 是否有效、参数是否与 Python 函数签名一致；执行时先解析原始 JSON，再检查字段、必填项、类型和取值范围。

实现上要求顶层禁止额外字段，拒绝重复 JSON 字段、非有限数字和 Schema 引用；不会把字符串 `"12"` 自动转换成数字 `12`。这让错误在进入业务函数之前暴露，也避免 Schema 引用触发隐式的外部资源读取。除零等业务条件仍由 handler 检查。

### 3. 工具注册：受控查找，定义错误尽早失败

`ToolRegistry` 用内存字典保存“工具名 → `RegisteredTool(spec, handler)`”。工具名必须唯一，Schema 和函数签名在注册时校验，配置错误直接抛出 `ToolDefinitionError`，避免运行任务后才发现工具不可用。

注册、查找和列出说明时都对 `ToolSpec` 做深拷贝，防止调用方修改嵌套 Schema，意外改变已注册的定义。执行时只查找开发者注册的函数，不使用 `eval` 执行模型生成的代码。

### 4. 统一执行入口：集中控制流程，业务工具保持独立

`ToolExecutor` 统一组织“查找 → 校验参数 → 检查权限 → 执行 → 校验输出 → 包装结果”。每个 handler 只接收业务参数、返回业务数据，无需重复实现权限、计时和错误包装。

执行器通过构造参数接收 Registry、Policy 和事件接收器；`ToolService` 用 Protocol 约定对外接口。这样可以在保持调用接口的前提下扩展执行实现，新增同类同步工具通常只需定义、注册和授权。

`factory.py` 负责组装这些依赖：`create_tool_registry(workspace, search_api_key=...)` 集中注册内置工具，每次返回独立实例；`create_executor()` 根据显式指定的权限类别生成授权快照，`create_readonly_executor()` 是只读场景的简化入口。多个执行器可以共享同一注册表，并使用各自的权限策略；工具方法绑定在各自的实现对象上，没有全局单例。

### 5. 错误分层：区分配置错误、业务失败和意外异常

注册配置错误直接抛异常；调用过程中的已知失败用 `ToolFailure` 表达，再转成包含 `error_code`、错误信息和 `retryable` 的 `ToolResult`。上层 Agent 可以根据结构化结果决定修正参数、换工具或结束任务。

未预料异常统一返回通用 `EXECUTION_ERROR`，详细堆栈留在本地诊断日志，不直接交给模型。错误信息的边界也需要明确：handler 主动抛出的 `ToolFailure` 信息会回传，因此应由工具开发者控制内容。

### 6. 资源与副作用控制：限制载荷，明确执行能力

输入参数和 handler 返回数据默认分别限制为 **64 KiB**，输出必须能序列化为有限 JSON。这控制了调用载荷大小，但不是完整的模型 token 预算管理，也不限制 handler 执行期间的内存和 CPU 使用。

当前同步执行器不自动重试、不并发调用；`idempotent` 和 `retryable` 仅提供信息。工具已执行但输出超限时返回 `OUTPUT_TOO_LARGE`，避免盲目重试造成重复写入等副作用。Executor 没有通用进程沙箱或强制中断 handler 的能力，因此 `ToolSpec.timeout_seconds` 必须为 `None`；网络和子进程工具在自身实现中控制超时，Shell 的同名调用参数不属于这个工具定义字段。

内置工具在 handler 内控制资源：`read` 每次最多返回 8 KiB，`write` 每次最多写 32 KiB；`fetch` 读取最多 128 KiB 的响应、返回最多 8 KiB 文本；搜索响应最多读取 256 KiB，再裁剪标题和摘要。`shell` 使用独立子进程，默认 10 秒、最多 30 秒，并分别保留 stdout/stderr 的前 4 KiB。它支持停止自己的进程组，但不改变 Executor 无法强制中断任意 Python handler 的限制。

### 7. 协议隔离与调用关联：内部对象保持稳定

`adapters.py` 将 Responses API 格式转换为内部的 `ToolSpec`、`ToolCall` 和 `ToolResult`。模型接口的字段处理集中在适配层，业务函数无需依赖 OpenAI SDK；以后接入其他协议时，可以另写适配器复用内部执行流程。

`call_id` 从调用请求原样保留到返回项，用于关联结果与原始调用。
ToolExecutor 本身不去重；Runtime 使用持久化 `executed_calls` 保证同一 run 内相同 call_id 不重复执行。

### 8. 可观测性：能追踪执行，也避免日志影响业务

执行器通过事件接口发出 `tool.started`、`tool.completed` 或 `tool.failed`，用 `run_id` 和 `call_id` 关联一次任务与具体调用，并记录工具名、状态、错误码和耗时。事件载荷不包含参数和返回数据。

`ToolExecutor._emit()` 将事件名、载荷和上下文中的 `run_id` 包装成 `AgentEvent`，再交给注入的 `events.emit(event)`。`emit` 是普通方法名，不是 Python 关键字。演示中的 `ConsoleEvents.emit()` 负责打印；以后可替换为日志或任务轨迹接收器，未配置接收器时直接跳过。

`tool.started` 在查找、参数和权限检查前发出，表示开始处理请求；`tool.completed` 表示执行及输出校验成功；`tool.failed` 表示处理失败，可能尚未调用业务函数，也可能执行后输出校验失败。`metadata.copy()` 给开始事件一份独立的浅拷贝字典；当前载荷只有工具名和调用 ID 两个字符串，能避免接收器修改字典影响后续事件。

事件后端失败时只记录警告，不重新执行工具。这样日志系统故障不会导致真实动作重放。当前提供的是可接入的事件机制，尚未实现持久化审计系统。

### 9. 文件与命令：资源范围和操作权限分开控制

`Workspace` 绑定入口传入的工作目录。`read` 和 `write` 拒绝目录跳转、符号链接、目录外路径，以及 `config.json`、`.env`、`.env.*` 和 `.git`。`read` 用有界二进制读取再按 UTF-8 解码；分页时把 `next_offset` 传回，避免截断中文字符。`write` 先写同目录临时文件，再用原子操作发布；默认不覆盖，即使文件在检查后被别的调用创建也会拒绝。

`shell` 在经过检查的 `cwd` 中启动 `/bin/sh`，支持管道和重定向；它能修改或删除主机文件，因此归入 `destructive`。命令不自动继承父进程中的 API key 等环境变量。执行器成功返回只表示取得了命令运行结果，命令是否成功仍需检查 `exit_code`；超时返回 `SHELL_TIMEOUT`，不会自动重试。

工作目录检查不等于操作系统隔离：文件工具不防御恶意进程并发替换父目录；Shell 命令也能自行 `cd`、访问绝对路径、读取文件中的凭据或启动脱离进程组的程序。当前 Shell 支持 Linux/macOS/WSL；需要运行不可信命令时，应把进程放进容器或操作系统沙箱，再沿用现有接口。

### 10. 网络工具：搜索找来源，抓取读正文

`WebSearchTool` 将查询交给 Tavily，返回标题、URL 和摘要；`FetchTool` 再读取选中的 URL。两者共享 `HttpClient`，避免在每个工具重复实现网络传输。HTTP 层只接受不含账号密码的 HTTP(S) URL，拒绝非公网地址；连接固定到检查过的解析结果，TLS 仍验证原域名，GET 重定向逐跳重新检查。携带搜索凭据的 POST 不跟随重定向。没有实现浏览器登录态、JavaScript 渲染、代理或验证码处理。

HTTP 连接使用超时和读取预算，正文读取另检查时间预算；系统 DNS 解析等阻塞操作仍受操作系统行为影响，不承诺整个 Python 函数的强制截止时间。返回的网页正文和搜索摘要都是不可信的外部资料，后续由 Context System 区分资料与指令。

搜索 API key 由入口通过 `load_tool_config()` 从根目录配置读取，再注入工厂；模型调用的 `key` 不会自动作为搜索凭据。具体 provider 固定为 Tavily，后续更换服务可替换这个适配器，保持工具名和返回结构。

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
| `ToolApproval` | `approval.py` | 对 write/destructive 等已授权敏感动作做执行前批准。 |
| `ToolExecutor` | `executor.py` | 对外主入口：持有 Registry 和 Policy，组织一次工具调用的完整过程。 |
| `ToolService` | `service.py` | 接口约定：声明注册、列出说明和执行三项能力，供调用方及未来替代实现遵循。它本身不执行工具。 |
| `Workspace` | `builtin/workspace.py` | 保存可信工作目录，供文件路径和命令初始目录检查共用。 |
| `FileTools` | `builtin/files.py` | 将工作目录绑定到 `read()` / `write()`，实现文本分页与原子写入。 |
| `HttpClient` / `HttpResponse` | `builtin/http_client.py` | 公共 HTTP 传输和有界响应，供抓取与搜索复用。 |
| `FetchTool` | `builtin/fetch.py` | 获取页面，检查内容类型并从 HTML 提取标题和正文。 |
| `WebSearchTool` | `builtin/web_search.py` | 封装 Tavily 鉴权、请求和搜索结果格式转换。 |
| `ShellTool` | `builtin/shell.py` | 启动和回收 Shell 进程组，收集有界输出和退出码。 |

上层 Agent 主要使用 `ToolExecutor` 的三个接口：

| 接口 | 输入 | 输出 |
| --- | --- | --- |
| `register(spec, handler)` | 工具说明和业务函数 | 无；定义不合法时抛异常。 |
| `list_specs()` | 无 | 当前策略允许使用的 `ToolSpec` 列表。 |
| `execute(call, context)` | 调用请求和执行上下文 | 统一的 `ToolResult`。 |

`context` 使用公共模块的 `ExecutionContext`，包含用户、会话和本次运行的 ID；当前执行器主要用它关联执行事件。

`errors.py` 中还有两个异常类：`ToolDefinitionError` 表示注册配置错误；`ToolFailure` 表示可解释的调用失败，例如除零，由执行器转换成失败的 `ToolResult`。

### 配合这些类工作的函数

不是每个职责都需要一个类，下面几组辅助函数参与组装和执行流程：

| 位置 | 函数 | 作用 |
| --- | --- | --- |
| `factory.py` | `create_tool_registry()`、`create_executor()`、`create_readonly_executor()` | 集中注册工具，按权限类别创建执行器；需要工具名级别的细分授权时仍可直接创建 Policy 和 Executor。 |
| `../config.py` | `load_tool_config()` | 由入口读取 `tools.workspace` 和 `tools.web_search`，不向模型公开搜索凭据。 |
| `validation.py` | `validate_definition()`、`parse_arguments()` | 前者在注册时校验工具定义和函数签名；后者在执行时解析 JSON 并按 Schema 校验参数。 |
| `adapters.py` | `to_responses_tool()`、`from_responses_call()`、`to_responses_output()` | 分别转换工具说明、模型调用请求和工具执行结果。 |

handler 可以是普通函数，例如 `calculate()`，也可以是绑定了工作目录或网络客户端的实例方法，例如 `FileTools.read()`。它们只接收 Schema 定义的业务参数，返回业务数据；已知失败抛出 `ToolFailure`，由 Executor 统一包装。

## 四、这些对象怎样交互串起来

### 1. 启动时：把工具装进系统

常用入口先调用 `create_tool_registry()` 集中注册工具，再调用 `create_readonly_executor()` 根据注册表创建只读策略和执行器。Registry 注册时校验定义，把说明和函数封装为 `RegisteredTool` 保存起来；工厂根据权限类别生成授权名单，交给 Executor 使用。

```python
from full_agent.tool_system.factory import create_readonly_executor, create_tool_registry

registry = create_tool_registry(workspace=".")
executor = create_readonly_executor(registry)
```

新增内置工具时，在 `create_tool_registry()` 中增加 `registry.register(spec, handler)`。若其权限类别为 `read_only`，之后创建的只读执行器会自动纳入它；写入和破坏性工具需要单独配置授权。

```text
create_tool_registry()
    -> ToolSpec + handler
    -> ToolRegistry.register()
    -> validate_definition()
    -> 按工具名保存 RegisteredTool(spec, handler)
    |
    v
create_readonly_executor(registry)
    -> 筛选创建时的 read_only 工具名
    -> 创建 ToolPolicy
    -> 注入 ToolExecutor(registry, policy, events)
```

**注意：注册表示“系统知道这个工具”，授权表示“当前允许使用这个工具”。两者都满足才能执行。**

需要更细的权限时，可以直接创建 `ToolExecutor(registry=registry, policy=ToolPolicy(...))`。原有 `executor.register()` 仍可使用，但它只负责注册，不会修改既有授权名单。

如果当前任务明确需要写文件，可以按类别创建执行器，不必再列出全部工具名称：

```python
from full_agent.tool_system.factory import create_executor

executor = create_executor(
    registry,
    allowed_permissions=frozenset({"read_only", "write"}),
)
# 这时仍不允许 shell；启用 shell 需另外授权 destructive 类别。
```

敏感动作需要显式批准时：

```python
from full_agent.tool_system.approval import ApprovalDecision, CallbackApproval

approval = CallbackApproval(lambda request: ApprovalDecision(
    request.spec.permission != "destructive",
    "本任务只允许写入，禁止 Shell",
))
executor = ToolExecutor(registry=registry, policy=policy, approval=approval)
```

批准回调应快速、确定并遵守自己的超时；同步 Executor 仍不能强制中断任意 Python handler。

根目录 `config.json` 可在已有模型配置旁增加以下可选字段；`workspace` 相对于配置文件所在目录，目录需预先存在。此处为示例，程序不会改写本地真实配置：

```json
{
  "model": "xxx",
  "base_url": "xxx",
  "key": "xxx",
  "tools": {
    "workspace": ".",
    "web_search": {"provider": "tavily", "api_key": "xxx"}
  }
}
```

入口显式加载工具配置；离线演示不走这一步，不需要任何密钥：

```python
from full_agent.config import load_tool_config

settings = load_tool_config()
registry = create_tool_registry(
    workspace=settings.workspace,
    search_api_key=settings.web_search_api_key,
)
executor = create_readonly_executor(registry)
```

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

想对照代码看一遍，可以从 `__main__.py` 的 `main()` 进入：它创建临时目录和演示文件，再由 `_run_demo()` 将注册、说明转换、执行和结果转换串在一起。运行 `python3 -m full_agent.tool_system` 可查看离线演示，覆盖计算、读取、拒绝写入/命令和搜索缺少配置等情况，不请求模型或外部网络。

离线测试使用 `python3 -m unittest discover -s full_agent/tests -v`。文件和命令测试只操作临时目录；HTTP 测试使用本地测试服务和受控地址解析，搜索测试注入模拟响应，不使用真实凭据。

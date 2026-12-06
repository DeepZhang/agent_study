# Agent Study

一个从最小模型调用逐步学习、手写和构建模块化 Agent 的 Python 工程。

学习重点是看清一次任务的完整执行过程：模型接收什么、为什么调用工具、程序如何执行、结果怎样回到模型，以及后续如何加入记忆、规划、RAG 和上下文管理。

## 工程组成

| 目录 | 学习内容 | 当前状态 |
| --- | --- | --- |
| `miniloop/` | 使用 OpenAI SDK 的 Responses API 完成最小模型调用 | 可运行；每次输入独立请求，不维护对话历史。 |
| `toolloop/` | 手写“模型请求工具 → 本地执行 → 回传结果 → 继续或结束”的循环 | 可运行；包含计算器工具、逐轮输入输出和最多 10 轮的执行限制。 |
| `full_agent/` | 按独立 system 划分完整 Agent 的能力边界 | 已建立数据契约与接口骨架，已实现 `tool_system`；完整 Agent 执行循环尚未实现。 |

```text
agent_study/
├── README.md
├── config.json             # 本地创建，已被 Git 忽略
├── miniloop/main.py         # 最小模型调用
├── toolloop/main.py         # 手写工具循环
└── full_agent/
    ├── tool_system/         # 已实现：工具注册、校验、权限和执行
    ├── memory_system/       # 接口骨架：记忆保存与召回
    ├── planning_system/     # 接口骨架：任务计划与评估
    ├── rag_system/          # 接口骨架：文档索引与检索
    ├── context_system/      # 接口骨架：上下文组装与预算
    ├── llm/                 # 模型访问接口
    ├── runtime/             # Agent 主循环与检查点接口
    ├── observability/       # 事件接口
    ├── core/                # 公共数据类型
    └── tests/               # 工具系统测试
```

## 环境与依赖

使用 Python 3.10 或以上版本，在工程根目录执行以下命令。建议在自己的 Python 虚拟环境中安装依赖。

```bash
python3 -m pip install openai -r full_agent/requirements.txt
```

- `openai` 用于 `miniloop` 和 `toolloop` 的模型请求。
- `jsonschema` 由 `full_agent/requirements.txt` 声明，用于工具参数校验。
- 下文的测试使用 Python 标准库 `unittest`，无需额外安装 pytest。

## 本地配置

运行需要访问模型的示例前，在**工程根目录**手动创建 `config.json`：

```json
{
  "model": "xxx",
  "base_url": "xxx",
  "key": "xxx"
}
```

把 `xxx` 分别替换为实际模型名称、API 基础地址和 API key。配置的服务需要支持示例使用的 Responses API；运行 `toolloop` 时还需要支持函数工具调用。

三个目录共用这一份根目录配置。`config.json` 已加入 `.gitignore` 并停止版本跟踪，本地修改不会进入正常的 Git 提交。离线查看工程结构和演示工具系统不需要这份配置。

## 运行示例

以下命令均在工程根目录执行。

### 1. 最小模型调用

```bash
python3 miniloop/main.py
```

输入问题后回车发送，输入 `exit` 或 `quit` 退出。建议先从 `main()` 看起，理解配置加载、客户端创建、请求发送和文本结果读取。

### 2. 手写带工具的循环

```bash
python3 toolloop/main.py
```

直接回车会使用示例任务：“先计算 12 加 8，再把上一步的结果乘以 3”。程序会打印每轮模型请求、模型响应、工具调用和工具结果。

重点观察 `run_agent()`：

```text
发送当前历史和工具说明
    -> 接收模型输出
    -> 本地执行 function_call
    -> 按 call_id 追加 function_call_output
    -> 进入下一轮，直到模型不再请求工具或达到轮数上限
```

历史在单次任务的循环中保存在内存中，尚未实现跨任务记忆或持久化。这两个示例会访问配置中的模型服务。

### 3. 模块化 Agent 工程

查看当前模块状态：

```bash
python3 -m full_agent
```

仅检查本地配置，不请求模型：

```bash
python3 -m full_agent --check-config
```

离线演示工具系统：

```bash
python3 -m full_agent.tool_system
```

演示在临时目录中使用模拟工具调用，覆盖计算、参数错误、文件读取、拒绝未授权写入/Shell 和搜索缺少配置；不读取模型配置，也不访问模型或外部网络。

## 工具系统与测试

`full_agent/tool_system` 已实现工具定义与注册、JSON Schema 参数校验、工具名及权限类别控制、统一执行结果、错误处理、输入输出大小限制、执行事件和 Responses 格式转换。

内置工具有 `calculate`、`read`、`write`、`fetch`、`web_search` 和 `shell`。文件工具绑定工作目录；抓取与搜索复用受控 HTTP 客户端；Shell 支持命令、超时及有界输出。只读执行器不允许 `write` 和 `shell`，启用 Shell 需要显式授权 `destructive`，其工作目录不提供主机隔离。

通过 `factory.create_tool_registry()` 集中注册工具，再用 `factory.create_readonly_executor(registry)` 创建只读执行器，无需在入口重复列出工具名。只读授权名单在创建时固定；其他类别可以通过 `create_executor(registry, allowed_permissions=...)` 显式授权。

`web_search` 当前使用 Tavily，需在根目录配置的 `tools.web_search` 中设置 `provider: "tavily"` 和独立的 `api_key`。`tools.workspace` 可配置文件工具工作目录，相对路径以 `config.json` 所在目录为基准。入口使用 `load_tool_config()` 加载并注入工厂；未配置搜索密钥时返回 `TOOL_NOT_CONFIGURED`，不会复用模型密钥。完整配置示例见工具系统设计说明。

运行当前 40 项单元测试：

```bash
python3 -m unittest discover -s full_agent/tests -v
```

测试可离线运行，仅使用临时目录、本地测试 HTTP 服务和模拟搜索响应。当前执行器同步执行，不自动重试、不并发，也不提供强制中断普通 Python 函数的能力；Shell 工具在自己的子进程中实现超时与进程组清理。

## 后续学习方向

在现有工具系统的基础上，逐步接入模型层、基础上下文和最小 Runtime，再补充记忆持久化、RAG、规划、上下文压缩和任务恢复。各能力保持独立包，由 Runtime 组织协作。

详细设计与阅读入口：

- [模块化 Agent 整体规划](full_agent/README.md)：系统职责、数据流和后续实现顺序。
- [Tool System 整体设计说明](full_agent/tool_system/README.md)：架构技术要点、核心类、对外接口和交互流程。

# Agent Study

一个从最小模型调用逐步学习、手写和构建模块化 Agent 的 Python 工程。

学习重点是看清一次任务的完整执行过程：模型接收什么、为什么调用工具、程序如何执行、结果怎样回到模型，以及后续如何加入记忆、规划、RAG 和上下文管理。

## 工程组成

| 目录 | 学习内容 | 当前状态 |
| --- | --- | --- |
| `miniloop/` | 使用 OpenAI SDK 的 Responses API 完成最小模型调用 | 可运行；每次输入独立请求，不维护对话历史。 |
| `toolloop/` | 手写“模型请求工具 → 本地执行 → 回传结果 → 继续或结束”的循环 | 可运行；包含计算器工具、逐轮输入输出和最多 10 轮的执行限制。 |
| `full_agent/` | 按独立 system 划分完整 Agent 的能力边界 | 已实现工具、记忆、Skill、规划、RAG、上下文、Runtime 恢复、评估、Observability 与多 Agent 协同，并接通 Plan/Build/Verify/Fix 循环。 |

```text
agent_study/
├── README.md
├── config.json             # 本地创建，已被 Git 忽略
├── miniloop/main.py         # 最小模型调用
├── toolloop/main.py         # 手写工具循环
└── full_agent/
    ├── tool_system/         # 已实现：工具注册、校验、权限和执行
    ├── memory_system/       # 已实现：持久化、版本、遗忘与本地语义召回
    ├── skill_system/        # 已实现：技能解析、选择、版本绑定和输出校验
    ├── skills/              # SKILL.md 示例与延迟加载资源
    ├── planning_system/     # 已实现：计划、依赖、重规划与独立验收
    ├── rag_system/          # 已实现：结构化切分、混合检索、版本和来源校验
    ├── context_system/      # 已实现：上下文组装、预算、整组选择和快照
    ├── llm/                 # 可选 Responses API 适配
    ├── runtime/             # 四阶段循环、SQLite 恢复、租约、取消和后台任务
    ├── application/         # 统一单 Agent 入口：档案、知识库、学习计划与恢复
    ├── team_system/         # 能力路由、持久消息、并行 Worker 与依赖产物
    ├── evaluation_system/   # 固定场景评估、资源指标与基线回归
    ├── observability/       # 事件、JSONL/内存存储和 run/span/call 查询
    ├── core/                # 公共数据类型
    └── tests/               # 各系统、Runtime 与端到端测试
```

## 环境与依赖

使用 Python 3.10 或以上版本，在工程根目录执行以下命令。建议在自己的 Python 虚拟环境中安装依赖。

```bash
python3 -m pip install -r full_agent/llm/requirements.txt -r full_agent/requirements.txt
```

- `openai` 用于 `miniloop`、`toolloop` 及规划示例的显式 `--live` 模型请求。
- `jsonschema` 由 `full_agent/requirements.txt` 声明，用于工具参数及计划结构校验。
- `PyYAML` 由 `full_agent/requirements.txt` 声明，用于解析 `SKILL.md` front matter。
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
记忆系统默认也不需要模型 API 配置；可选 `memory` 配置及本地 Embedding 准备方式见记忆系统设计说明。

## 运行示例

以下命令均在工程根目录执行。

完整单 Agent 场景已接通各系统，建议从这里观察整体运行：

```bash
.venv/bin/python -m full_agent demo --trace
```

它使用明确标记的离线脚本模型，真实执行记忆召回、RAG、工具、上下文、Skill、规划和独立验收，
生成三天学习计划。`demo --live --trace` 显式切换真实 Responses 模型；示例数据与正常任务隔离。
自己的档案与资料通过 `profile`、`ingest` 准备，再运行 `run --live`，并支持 `status/cancel/resume`。
架构、接口、阅读顺序和完整命令见 [Agent Application 整体设计说明](full_agent/application/README.md)。

多 Agent 场景复用 Team System 的 Router、SQLite MessageBus 和独立 Worker Runtime，按“研究资料 → 计划生成”串联两个 Worker：

```bash
.venv/bin/python -m full_agent team-demo --trace
```

离线脚本模型下，检索、artifact 传递、依赖读取、计算器、上下文、Skill 和两层独立验收均实际执行。
真实模型使用 `team-demo --live --trace`；自己的档案与知识库可通过 `profile`、`ingest` 准备，再使用 `team-run --live`。
支持 `team-status`、`team-cancel` 与 `team-resume`。完整设计和当前向量检索边界见应用说明的“多 Agent 场景”。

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

离线演示记忆保存、版本修正、重开和逻辑遗忘：

```bash
python3 -m full_agent.memory_system
```

默认仅使用临时 SQLite，不需要 Embedding 依赖。真实语义召回使用本地 CPU 的 BGE 模型和 Qdrant 本地磁盘模式，
不调用付费 Embedding API。安装可选依赖并显式下载模型后运行：

```bash
.venv/bin/python -m full_agent.memory_system --prepare-model
.venv/bin/python -m full_agent.memory_system --semantic
```

依赖安装和完整运行说明见 [Memory System 整体设计说明](full_agent/memory_system/README.md)。

### 4. 规划与 Harness 闭环

```bash
.venv/bin/python -m full_agent.planning_system
```

默认使用标注为脚本的离线模型，配合真实计算器、独立验收和 SQLite 记录，演示失败修复及计划 v1 → v2 的重新规划，最终通过验收得到 60。

需要接真实模型时显式运行 `.venv/bin/python -m full_agent.planning_system --live`；此时才读取根配置并发送 Responses API 请求。
设计、阅读入口及验收规则扩展方式见 [Planning System 与 Harness 整体设计说明](full_agent/planning_system/README.md)。

### 5. RAG 文档检索

```bash
.venv/bin/python -m full_agent.rag_system
.venv/bin/python -m full_agent.rag_system --semantic
```

默认使用临时文档和真实 SQLite FTS；--semantic 使用已缓存的本地 BGE 与 Qdrant，不请求生成模型。
支持 Markdown、TXT 和文字 PDF，提供结构化切分、版本发布、中文关键词/向量混合检索、来源位置和两个只读工具。
[RAG System 整体设计说明](full_agent/rag_system/README.md) 说明切分预算、索引重试、核心类和阅读顺序。

### 6. Skill System

```bash
.venv/bin/python -m full_agent.skill_system
```

离线演示加载 `SKILL.md`、根据任务选择技能、生成受控绑定、校验输出 schema，并按需读取技能资源。
设计说明见 [Skill System 整体设计说明](full_agent/skill_system/README.md)。

## 工具系统与测试

`full_agent/tool_system` 已实现工具定义与注册、JSON Schema 参数校验、工具名及权限类别控制、统一执行结果、错误处理、输入输出大小限制、执行事件和 Responses 格式转换。

内置工具有 `calculate`、`read`、`write`、`fetch`、`web_search` 和 `shell`。文件工具绑定工作目录；抓取与搜索复用受控 HTTP 客户端；Shell 支持命令、超时及有界输出。只读执行器不允许 `write` 和 `shell`，启用 Shell 需要显式授权 `destructive`，其工作目录不提供主机隔离。

通过 `factory.create_tool_registry()` 集中注册工具，再用 `factory.create_readonly_executor(registry)` 创建只读执行器，无需在入口重复列出工具名。只读授权名单在创建时固定；其他类别可以通过 `create_executor(registry, allowed_permissions=...)` 显式授权。

`web_search` 当前使用 Tavily，需在根目录配置的 `tools.web_search` 中设置 `provider: "tavily"` 和独立的 `api_key`。`tools.workspace` 可配置文件工具工作目录，相对路径以 `config.json` 所在目录为基准。入口使用 `load_tool_config()` 加载并注入工厂；未配置搜索密钥时返回 `TOOL_NOT_CONFIGURED`，不会复用模型密钥。完整配置示例见工具系统设计说明。

运行常规回归测试：

```bash
python3 -m unittest discover -s full_agent/tests -v
```

测试可离线运行，仅使用临时目录、本地测试 HTTP 服务和模拟搜索响应。当前执行器同步执行，不自动重试、不并发，也不提供强制中断普通 Python 函数的能力；Shell 工具在自己的子进程中实现超时与进程组清理。

记忆系统新增会话及任务隔离、消息幂等、版本更新、事务回滚、重启、逻辑遗忘和索引恢复测试。
缺少 Qdrant 时跳过对应可选测试。准备真实本地模型后，启用全部 215 项测试（含 4 项真实模型集成测试）：

```bash
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v
```

规划与 Runtime 测试覆盖依赖、重规划、失效传播、修复、全局验收、预算、权限、SQLite 恢复、租约、非幂等副作用拒绝和协作取消。新增评估测试覆盖成功、Fix、Replan、预算耗尽与恢复基线；上下文测试覆盖摘要原文取回和实际 usage 校准。可选 OpenAI SDK 用例使用本地模拟 HTTP，不调用付费生成模型。

## 后续学习方向

多 Agent 协同已增加 AgentRegistry、AgentRouter、SQLiteMessageBus 和 TeamCoordinator。
入口提交固定任务 DAG，Router 按能力、权限和负载分配 Worker，消息队列原子领取并带租约。
各 Worker 复用独立 Runtime 验收，仅交换依赖产物和摘要。离线演示使用脚本模型和真实计算器。

```bash
python3 -m full_agent.team_system
.venv/bin/python -m unittest full_agent.tests.test_team_system -v
```

基础 Runtime 已支持按步骤执行、独立验收、修复、有限重规划、SQLite 检查点恢复、租约和协作取消。自动记忆只会按可信用户召回，并只处理调用方明确提交的长期候选；不会把每轮模型文本自动写成事实。

详细设计与阅读入口：

- [模块化 Agent 整体规划](full_agent/README.md)：系统职责、数据流和后续实现顺序。
- [Tool System 整体设计说明](full_agent/tool_system/README.md)：架构技术要点、核心类、对外接口和交互流程。
- [Memory System 整体设计说明](full_agent/memory_system/README.md)：存储与版本原理、语义召回、触发时机、类之间的交互及阅读入口。

- [Planning System 与 Harness 整体设计说明](full_agent/planning_system/README.md)：计划、依赖、独立验收、修复与重新规划。

- [RAG System 整体设计说明](full_agent/rag_system/README.md)：文档切分、索引发布、混合检索、来源校验和工具接入。

- [Skill System 整体设计说明](full_agent/skill_system/README.md)：SKILL.md 格式、渐进加载、版本绑定、工具权限和输出校验。

- [Context System 整体设计说明](full_agent/context_system/README.md)：System/User/Tool/历史取舍、预算、阶段配额、压缩和请求快照。
- [Observability 整体设计说明](full_agent/observability/README.md)：事件 ID 与 span 的区别、执行链关联、JSONL 存储和按 run/span/call 查询。
- [Runtime 持久化、恢复与可靠性](full_agent/runtime/README.md)：版本化状态、租约、副作用安全边界、取消与后台任务。
- [Evaluation System](full_agent/evaluation_system/README.md)：固定场景、状态/资源断言和基线回归。
- [Team System 整体设计说明](full_agent/team_system/README.md)：能力登记与路由、事务消息、Worker 隔离、产物、租约和恢复。

上下文离线演示：`python3 -m full_agent.context_system`。
剩余模块的作用与顺序见 [工程后续能力](full_agent/README.md#剩余模块与后续能力)。

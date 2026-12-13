# Context System 整体设计说明

## 1. 这个系统做什么

上下文系统决定每次模型调用实际看到哪些信息，并保证请求符合输入预算和工具交互协议。
记忆负责保存和召回事实，RAG 负责检索资料，规划负责确定当前步骤；上下文负责选择、组织这些输入。
原始信息仍由来源系统保留，上下文只是本次请求的视图，不覆盖原文，也不重新执行工具。

```text
任务契约 / 当前步骤 / 验收反馈 / 原始工具历史
                        + 宿主提供的候选记忆和 RAG
                                      |
                  adapters -> ContextItem 列表
                                      |
               Select：必需项 + 相关性 + 阶段软配额
                                      |
              Summarize：压力下压缩旧的完整工具交互
                                      |
              Construct：Responses 请求 + 全请求计数
                                      |
                   协议检查 -> ContextSnapshot
                                      |
                      RunControl -> 模型
```

Gather 的检索动作由宿主触发。context_provider 可绑定当前可信用户的 Memory/RAG 适配器；
ContextManager 本身不检索、不联网，不创建第二个 Agent 循环。

## 2. 上下文满时怎么取舍

### 2.1 不同类型的固定处理规则

| 类型 | 保存内容 | 取舍规则 |
| --- | --- | --- |
| System instructions | 固定规则、阶段规则、格式要求 | 全部计入预算，原样保留；按阶段由调用方提供，不自动改写 |
| Tool definitions | 当前步骤授权工具的完整说明和 Schema | 使用已有 required_tools 与执行器授权交集，原样保留；不裁剪参数 |
| User / task | 原始目标、有效约束、当前步骤和输出 Schema | 必需项，不参与淘汰或压缩 |
| 依赖与验收 | 当前步骤直接依赖结果、Fix 的失败报告与上次尝试 | 放入必需任务契约，不以摘要替代验收证据 |
| 当前工具交互 | 原生 reasoning、多次 function_call 和对应 output | 整组必需，保持 call_id 和原顺序，绝不半组删除 |
| 较旧工具历史 | 已完成且当前不在近期保护窗口内的交互 | 压力下可整体换为有损执行记录预览，再参与预算选择 |
| 其他历史 | 非直接依赖的步骤结果和背景 | 按优先级、相关性和阶段配额选择，预算不足可排除 |
| Memory / RAG | 已召回的事实、文档证据与来源 | 外部资料，筛除失效、被替代、重复、低相关项，余额内选入 |

required 与 trust_level 是独立维度：工具结果即便必需，也不能提升为可信指令。
只有 instructions 使用系统指令位置；普通资料包装为含来源与信任标签的 user 消息。
工具历史、记忆、RAG 不能声明 trusted_contract，原生资料也不能声明 system/developer 角色。
这些规则是角色边界，不保证彻底消除提示词注入；调用方仍须在可信 instructions 中说明外部资料不是指令。

用户后续修改要求时，由宿主更新 TaskSpec 或重新创建任务；ContextManager 不靠文本猜哪个要求有效。
可选旧项设置 valid=False 或 superseded_by 后排除；必需契约若被标为失效，则报错要求宿主解决冲突。
不把“最后一条消息”自动当作比原始任务更高权限。

### 2.2 预算与阶段软配额

```text
输入上限 = window_tokens - output_reserve - safety_margin

输入上限 = 必需部分 + 剩余弹性空间
```

instructions、工具 Schema、任务、资料、原生历史和协议格式开销全部计数；
max_output_tokens 与 output_reserve 使用同一个值，避免模型适配器额外预留不一致。
默认本地策略为窗口 32768、输出 4096、安全余量 1024；这是学习版配置，不是对未知模型真实容量的推断。
宿主应按所用服务配置窗口和安全余量。

弹性空间首轮按下表分配；某类用不完时，第二轮将剩余预算交给其他类别：

| 阶段 | 执行历史 / 非直接依赖结果 | RAG | Memory |
| --- | --- | --- | --- |
| Build | 50% | 30% | 20% |
| Fix / Verify | 70% | 20% | 10% |
| Plan / Replan | 30% | 40% | 30% |

配额可以通过 ContextPolicy.phase_shares 覆盖，各阶段总和必须为 1。
这些是弹性部分的软配额；工具定义、任务契约和当前交互不受百分比限制。
当前规划入口只发送必需规划契约，不自动检索背景；表中规划配额供宿主额外传入候选资料时使用。

可选项按 priority 数字越小越优先、relevance 越高越优先、同等条件较新优先排序。
默认最低相关性 0.05；RAG/Memory 适配器使用召回名次生成初始相对相关度，不解释为概率。
token_estimate 字段仅为兼容的提示信息，不信任调用方估计；每次尝试都对完整候选请求重新计数。

### 2.3 达到预警线的处理顺序

1. 校验任务与工具交互；不能通过淘汰隐藏无效 call_id。
2. 排除失效、被替代、低相关和重复的可选资料，group_id 相同的项一起处理。
3. 先计算必需项，放不下立即返回 ContextOverflow，不能悄悄删任务要求。
4. 默认达到输入上限的 80% 时，尝试压缩较旧、完整且可压缩的工具组。
5. 依阶段配额与优先级选择可选组，再借用空余配额；放不下的整组记录为 budget 排除。
6. 对最终请求再次校验协议并计数，保存快照后才允许发给模型。

预警线用于提前整理，不意味着一定要削到 80% 以下。较旧交互若未压缩仍然可放下，不强制丢失原文。
必需内容放不下时 Runtime 结束为 exhausted / context_budget，不计一次模型调用，也不会自动修改任务或循环重试。
本轮已实现一次确定性的恢复边界：先整组压缩旧工具历史，再排除可选资料；仍放不下就停止。
缩小步骤、切换更大窗口模型或向用户询问由上层任务策略决定，ContextManager 不擅自修改任务契约。

### 2.4 第一版压缩的具体边界

只压缩已完成工具组，保留工具名、call_id、可解析的 success/error_code，
每个原始工具结果最多 240 字符的预览，以及 preview_truncated 标记。
预览明确声明“不是已验收事实”；其 source 指向原始工具调用 ID，可从 Runtime 的 executed_calls/原始请求历史查回。
不输出、总结或推测 opaque reasoning 的内部内容。

摘要后体积没有变小就不用摘要。`Summarizer` 是可注入协议，默认使用确定性预览；
宿主可换成受控摘要器，但当前不会隐式联网或把摘要写回长期记忆。
每份摘要包含 original_item_id、source_id、原文 SHA-256 与 retrieval_key；
`InMemoryCompressionSourceStore` 保存有界原文副本，`resolve_compressed(summary_item_id)` 可按摘要 ID 取回。
生产环境可用文件或对象存储实现同一 `CompressionSourceStore` 协议。
无论实现方式如何，摘要都不等价于完整原文，也不能替代验收证据。
当前工具结果太大时明确预算失败；工具端分页、限长和产物引用仍是源头控制办法。

### 2.5 token 计数、快照与数据边界

生成模型不复用 BGE tokenizer。默认 ConservativeTokenCounter 使用 JSON 的 UTF-8 字节数加固定开销保守估算，
标记为 estimate；不是服务端精确 token 计数，对未知协议开销仍须安全余量。
可选 TiktokenCounter 由宿主明确指定 encoding（需另装 tiktoken），也标记协议估算，不根据自定义模型名猜编码。
RunControl 会把 Responses `usage.input_tokens` 记入历史，并交给 `UsageCalibrator`。
校准器只调整未来请求的安全余量；旧快照中的 estimated_input_tokens 保持原值，
另存 actual_input_tokens 与 usage_error_ratio，便于区分估算、真实反馈和新预算。

快照默认仅存在当前进程，最多 32 份、总计 8 MiB，返回深拷贝避免外部修改内部状态。
快照含实际请求、阶段、原始/最终估算、各类用量、选入项、排除原因、摘要覆盖关系和协议检查结果。
分类用量作诊断，不保证相加恰等于全请求计数。候选最多 1000 项，原始请求还有 Runtime 的 1 MiB 载荷限制。
超大单份快照明确报错，不静默绕过存储限制。

新快照存储不自动落盘；现有 Runtime 的 model_request 历史仍会保存实际请求，启用 Memory 后仍写入其会话库，
因此完整输入并非完全无持久化。配置 API key 不进入请求；用户资料本身可能敏感，磁盘与日志访问由宿主管理。
当前不提供自动识别任意正文中秘密的脱敏能力。

## 3. 核心类和对外入口

| 文件 / 类 | 作用 | 调用者 |
| --- | --- | --- |
| factory.py / create_context_service | 组装计数器、策略和快照存储 | 入口 / AgentServices |
| manager.py / ContextManager | build / inspect 门面，最终复核 | RunControl / 独立调用方 |
| adapters.py | 构造原生历史、记忆、RAG 的 ContextItem | Runtime / 宿主 context_provider |
| selection.py / ContextSelector | 必需预算、去重、整组选择、配额借用 | Manager |
| policy.py / ContextPolicy | 预警线、近期保护组数、相关性与阶段配额 | Selector / RunControl |
| compression.py / HistoryCompressor | 已完成工具历史的确定性有损预览 | Selector |
| compression.py / Summarizer、CompressionSourceStore | 可替换摘要协议和有界原文取回 | Selector / Manager |
| calibration.py / UsageCalibrator | 学习实际 usage 误差并调整未来安全余量 | Manager / RunControl |
| builder.py | 保留原生项、包装资料、检查调用关系 | Selector / Manager |
| token_counter.py | 请求级生成模型计数接口与估算实现 | Manager / Selector |
| snapshot_store.py / InMemorySnapshotStore | 按数量与字节限制保存进程内快照 | Manager |
| models.py / service.py | ContextItem、Budget、Request、Snapshot、Protocol | 所有调用方 |

```python
context = create_context_service()
snapshot = context.build(context_request)
payload = snapshot.request
saved = context.inspect(snapshot.snapshot_id)
original = context.resolve_compressed(summary_item_id)
context.observe_usage(snapshot.snapshot_id, model_response.usage)
```

## 4. 怎么接到现有 Agent，代码从哪里看

AgentServices 现在持有 context 和 context_config；RunControl.respond() 是所有模型请求的统一入口。
规划、重新规划、Build、Fix 的每轮工具续接均先构建上下文，再计模型调用次数和发送请求。
模型请求记录中增加 context_snapshot ID 和取舍元数据；默认模型输出与工具结果仍记录原文。

ModelStepExecutor 保留原始步骤 history，ContextManager 只操作深拷贝。
任务、当前步骤、直接依赖的结果、失败反馈和上次尝试保留在首项契约；其他已验证结果是可选背景。
已有 required_tools 决定工具定义；默认保护最近一整轮工具交互，可配置 recent_tool_groups 增加保护。
构建模型原生历史时，多调用等待所有输出到齐才成组，禁止孤立结果、重复 call_id、缺失结果或 system 角色。

宿主可显式接入候选召回，不把用户身份交给模型：

```python
def provide_context(execution_context, task, step):
    # memory / rag 由宿主按可信 execution_context 绑定并查询。
    return memory_items(recalled_records) + evidence_items(retrieved_evidence)

executor = ModelStepExecutor(model, tools, context_provider=provide_context)
services = AgentServices(planning, executor, verifier,
    context=create_context_service(policy=ContextPolicy(compact_at=0.8)),
    context_config=ContextConfig(window_tokens=32768, output_reserve=4096, safety_margin=1024))
```

provider 每个步骤尝试调用一次，结果在该次工具循环复用；需要再次检索仍走 RAG 工具。
当前不默认搜索所有会话和知识库，也不把每轮交互自动抽取为长期事实。

建议阅读顺序：__main__.py 看输入输出；models.py 看分类；policy.py 看规则；manager.py/selection.py 看取舍；
builder.py 看协议；最后看 runtime/control.py、execution.py 和测试，看如何进入完整 Plan/Build/Verify/Fix。

## 5. 配置、演示和验证

配置由 load_context_config() 显式读取，规划演示 --live 会注入该配置，不改写根 config.json：

```json
{"context": {"window_tokens": 32768, "output_reserve": 4096, "safety_margin": 1024}}
```

```bash
.venv/bin/python -m full_agent.context_system
.venv/bin/python -m full_agent.planning_system
.venv/bin/python -m compileall -q full_agent
.venv/bin/python -m unittest full_agent.tests.test_context_system -v
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -q
```

上下文演示使用小预算展示旧记录压缩和无关记忆排除，不访问 API。
新增测试覆盖必需信息、工具 Schema 成本、组完整性、原生 reasoning、压缩来源与原文摘要、
配额借用、快照隔离、identity/role 边界、实际 usage 校准和溢出停止。
加入 Runtime、自动记忆、Skill、评估和可靠性增量后，当前全工程共 189 项测试；其中 4 项真实本地 BGE 集成测试需显式启用并准备模型。

# Planning System 与 Harness 整体设计说明

## 一、这个系统是做什么的

这次实现把“先规划，再执行，验证不通过就修复”变成一个可以运行的程序流程：

```text
用户目标、固定约束、整体验收规则
    ↓
Plan：拆解步骤，确定依赖、产物和步骤验收规则
    ↓
Build：执行一个就绪步骤，可进行多次工具调用
    ↓
Verify：检查真实产物与证据
    ├─ 当前步骤通过 → 执行下一步
    ├─ 实现有问题 → Fix → 再 Verify
    ├─ 方案不适用 → 重新 Plan
    └─ 所有步骤通过 → 重新检查各步骤 + 任务整体验收 → 完成
```

这里有两个配合工作的部分：

- **Planning System**：负责计划提议、结构检查、依赖选择和重新规划。
- **Runtime**：负责阶段流转、实际执行、独立验收、修复调度、预算和停止条件。

模型可以提出行动和候选产物；是否真正完成由程序注册的验收规则决定。
这是本版落实 Harness 思想的重点：让状态转换、验收门槛和执行限制由代码控制。

当前采用一个 Agent、一个模型、串行执行。依赖图用于确定先后关系，不代表已经支持并发。
模型适配、工具执行和 SQLite 交互记录已经连接；RAG 可通过只读适配工具接入；
上下文预算、自动记忆边界、SQLite 跨进程恢复、租约与协作取消均已接入。

## 二、实现思路：架构上的技术要点

### 1. 任务契约和执行计划分开

`TaskSpec` 由可信入口创建，保存原始 goal、constraints 和 acceptance_checks，是不可变对象。
acceptance_checks 是**预先注册的整体验收规则 ID**，不能为空。

模型只返回 steps，不能提交新目标来替换原始任务，不能修改原始约束或删除整体验收规则。
自然语言约束同时进入模型输入；需要强制保证的条件应落实为验收规则，不能只写在提示词里。

`PlanStep` 保存 step_id、objective、expected_output、completion_criteria、depends_on、required_tools。
其中 completion_criteria 是已注册的步骤规则 ID，规则描述由程序提供。
计划版本、步骤状态和结果引用由程序填写，模型不能返回 status=completed 来跳过执行。

### 2. 计划先检查，再执行

`parse_plan()` 对计划做两层检查：

- JSON 结构：字段、类型、大小、必填项及多余字段；最多 30 个步骤。
- 执行语义：步骤 ID 唯一，依赖存在、没有环，工具已授权，规则已注册且作用域正确。

模型生成普通 JSON，本地用 JSON Schema 和业务规则校验，不依赖服务端支持 strict 输出格式。
非法 JSON、重复键、非有限数字、未完成响应和不合法计划会终止运行，不自动猜测或修补后执行。

调度器只选择“pending 且所有依赖已经 completed”的步骤。
没有就绪步骤时还要检查是否全部完成，不能把死锁或未验证状态当成结束。

### 3. 执行完毕和验证通过是两个状态

```text
pending → running → awaiting_verification → completed
                            ↓
                       验证失败
                            ↓
                重置为 pending，调度 Fix
```

`StepResult` 是候选产物，包含内容、实际工具结果和来源引用。
每次尝试由 Runtime 分配新的 artifact_id；失败产物保留在 attempts，只有通过的结果进入 results。

`ModelStepExecutor` 在单个步骤里运行 Responses 工具交互：
function_call → ToolExecutor 执行 → 按 call_id 回传 function_call_output → 模型继续。
reasoning 等原生输出项也保留在本次交互历史中。程序不要求模型输出内部思维链。

执行模型只能提出 verify、replan 或 waiting_user。verify 表示“提交验收”，不是“已经通过”。

### 4. 独立验收，并与产物版本绑定

`VerificationRegistry` 由入口注册规则，模型只能引用规则 ID，不能创建处理函数或把失败改成通过。

| CheckResult 状态 | 含义 | Runtime 如何处理 |
| --- | --- | --- |
| passed | 有证据满足标准 | 本条通过，仍需检查其他规则 |
| failed | 已检查，发现具体问题 | 调度修复，或按报告调整方案 |
| unverifiable | 规则异常、缺失、作用域不符或返回无效结果 | 本次任务失败，保留未验证结论 |

步骤检查和任务检查分开。全部步骤通过后，还会重新检查各步骤产物，防止后续操作破坏先前结果，
然后执行 TaskSpec 中固定的整体验收规则。

`VerificationReport` 记录 plan_revision、step_id、规则结果和 result_ids。
Runtime 核对这些信息，拒绝用旧产物的报告批准新产物。
每条规则拿到独立上下文副本，不能通过修改传入对象影响其他检查或任务状态。

规则本身属于可信代码，检查是否充分仍由应用负责。代码任务可以注册真实测试结果、文件内容、
接口行为及测试基线检查；研究任务可以注册来源与证据检查，不能统一用“文本不为空”替代验收。

### 5. Fix 和重新规划分别解决什么问题

| 情况 | 处理 |
| --- | --- |
| 漏了条件、计算参数错误、产物不满足标准 | Fix 当前或报告指出的步骤 |
| 验证发现错误来自上游 | 上游和依赖它的步骤一起失效，先修复上游 |
| 假设失效、路径不适用、需要调整步骤 | 重新规划 |
| 整体验收失败但无法定位步骤 | 将报告交给规划器重新规划 |
| 缺少用户信息 | waiting_user，返回具体原因 |

Fix 输入包含原始任务、失败报告、上次候选产物和仍然有效的结果，修复后必须重新验收。
全局失败报告可以用 affected_step_ids 指出修复目标。

重规划时，规划器收到旧计划、已验证结果、最近一次尝试及失败反馈。
`PlanningManager` 创建递增 revision，检查结果是否可复用：
步骤定义和依赖必须一致，原步骤已通过，前置结果仍然有效。
改动或显式失效的上游使下游一起失效。旧计划、修改原因、失败尝试和报告继续保留。

### 6. 工具权限与预算由程序控制

计划只能引用执行器实际公开的工具；每步只暴露 required_tools，执行时再次检查步骤范围。
之后仍经过 ToolExecutor 的参数和权限检查，不能通过重规划扩大权限。

`RunControl` 在操作前计数，规划、执行和修复共享预算：

| 限制 | 默认值 |
| --- | --- |
| Build/Fix 总尝试次数 | 20 |
| 重新规划次数 | 2 |
| 工具调用次数 | 30 |
| 模型请求次数 | 40 |
| 修复次数 | 4 |
| 相同失败次数 | 3 |
| 总时间 | 300 秒 |

达到上限返回 exhausted，不伪装为完成。时间在操作前后检查，不强制中断普通 Python 函数；
模型客户端和外部验证操作还需自己的超时。本版 SDK 请求超时 60 秒，关闭 SDK 自动重试。

同一 run 内，相同 call_id 的相同调用复用已保存结果，参数不同则拒绝。
事件后端失败不重放工具；状态保存失败则终止。它们不构成跨进程的“恰好一次执行”保证。

### 7. 记忆、上下文和检查点怎样配合

注入 MemoryService 后，Runtime 创建 session/run，保存请求、模型原生输出、工具结果、计划、
候选产物和报告，并把阶段及已完成步骤写入工作记忆的 runtime.progress。
AgentServices 可注入 `AutomaticMemory`：步骤前按可信 user/run 召回，
验证通过后只处理调用方明确提取的候选；失败步骤不写长期事实。

`AgentState` 保存计划历史、有效结果、全部尝试、计数及调用记录。
默认 `InMemoryCheckpointStore` 只适合单进程演示。
`SQLiteCheckpointStore` 保存版本化 AgentState、执行租约和取消请求；`run()` 只启动干净新任务，
`resume()` 从检查点恢复，已完成步骤不重跑。工具执行前的 in-flight 意图与返回后的 executed_calls 分时落盘；
非幂等工具结果未知时以 side_effect_uncertain 失败，不自动重放。

模型输入统一经过 ContextService：带 token 预算、阶段取舍、旧工具摘要、来源快照和实际 usage 校准；
自动记忆通过 provider 接入，RAG 继续作为显式工具。超预算不会静默截断任务或验收规则。

## 三、各个类分别负责什么

| 文件 / 类 | 作用 | 主要接口 |
| --- | --- | --- |
| models.py / TaskSpec、Plan、PlanStep | 原始契约、计划、步骤与状态 | 目标、约束、依赖、规则和版本 |
| models.py / StepResult、ExecutedTool | 候选产物及真实工具证据 | action、content、artifact_id、tool_results |
| models.py / CheckResult、VerificationReport | 单条结果及完整报告 | 状态、原因、证据、受影响步骤、产物版本 |
| planner.py / ModelPlanGenerator | 调用模型提出计划 | generate |
| validation.py | 结构、依赖图和结果失效检查 | parse_plan、dependent_closure、step_signature |
| manager.py / PlanningManager | 规划入口、调度、重规划及结果复用 | create_plan、next_step、revise_plan |
| factory.py | 根据 ModelClient 创建规划服务 | create_planning_service |
| verification.py / VerificationRegistry | 注册可信函数，执行独立验收 | register、verify_step、verify_task |
| checks.py / ToolValueCheck | 核对真实工具结果、参数及产物文本 | 作为规则处理函数注册 |
| runtime/agent.py / Agent | 唯一外层阶段循环及安全恢复 | run、resume、cancel |
| runtime/agent.py / AgentServices | 由入口注入规划、执行、验证、存储 | 构造参数 |
| runtime/execution.py / ModelStepExecutor | 一个步骤的模型/工具交互 | capabilities、execute |
| runtime/control.py / RunControl | 共享预算、模型请求、工具去重和记录 | respond、execute_tool、check |
| runtime/models.py / AgentState、RunLimits | 状态、历史和停止边界 | 状态数据 |
| runtime/checkpoints.py / InMemoryCheckpointStore | 保存隔离副本供检查进度 | save、load |
| runtime/sqlite_store.py / SQLiteCheckpointStore | 版本化检查点、租约和取消请求 | save、load、lease、cancel |
| runtime/tasks.py / BackgroundTaskService | 后台提交、查询、取消和恢复 | submit、status、cancel、resume |
| llm/responses.py / ResponsesModelClient | 连接真实 Responses API | respond |

`service.py` 定义规划与验证协议；`runtime/execution.py` 定义步骤执行协议。
更换模型规划器或验收实现时，Runtime 继续依赖这些接口。

## 四、这些对象怎样交互串起来

### 1. 先跑离线演示

在仓库根目录运行：

```bash
.venv/bin/python -m full_agent.planning_system
```

默认使用明确标注的脚本模型，不代表真实 LLM 推理；计算器、计划校验、验收和 SQLite 记录都实际执行。
演示故意先计算出 19，发现错误后修复为 20，再触发一次重规划，最终得到 60。
可以看到计划 v1/v2、每次 Build/Fix 的产物、验证结果和模型/工具计数。

### 2. 对照完整调用顺序

1. 入口注册计算器和验收规则，创建 TaskSpec 与 AgentServices。
2. Agent 调用 PlanningManager，后者让 ModelPlanGenerator 提议计划并进行校验。
3. next_step 选择就绪步骤，ModelStepExecutor 通过 RunControl 请求模型和执行工具。
4. 候选返回，Agent 调用 VerificationRegistry；失败报告交回执行器进入 Fix。
5. 步骤通过后，结果才能进入 state.results，后续依赖步骤才解锁。
6. 要求重规划时，生成新版本并判断哪些已验证结果仍可复用。
7. 最后重新检查步骤和原始任务标准，全部通过才生成 completed。

最终回答由已验证的终端步骤产物确定性拼接，不额外调用模型改写一份未验收的答案。

### 3. 怎样扩展自己的验收规则

下面展示固定文件的内容检查。路径和要求由应用决定，不能由待验证模型重新指定：

```python
from pathlib import Path
from full_agent.planning_system.models import CheckDefinition, CheckResult, VerificationStatus
from full_agent.planning_system.verification import VerificationRegistry

verifier = VerificationRegistry()
report_path = Path("workspace/report.md")

def check_report(context):
    passed = report_path.is_file() and "学习安排" in report_path.read_text(encoding="utf-8")
    return CheckResult(
        "report_content",
        VerificationStatus.PASSED if passed else VerificationStatus.FAILED,
        "报告包含指定内容" if passed else "报告缺失或缺少指定内容",
    )

verifier.register(CheckDefinition("report_content", "报告包含学习安排", "step"), check_report)
```

这只是注册方式；应用需按任务补充足够检查，并另行注册 task 作用域的整体验收规则。
函数异常会得到 unverifiable；需要运行测试、访问网络的规则应设置自己的超时。

### 4. 连接真实模型

安装可选 SDK 后显式使用 --live：

```bash
.venv/bin/python -m pip install -r full_agent/llm/requirements.txt
.venv/bin/python -m full_agent.planning_system --live
```

只有 --live 才加载根 config.json 并发送模型请求，也可加 --config 指定文件。
任务仍是固定计算示例，验收预期由入口绑定，不随模型输出变化。
API 密钥只用于创建 SDK 客户端，不写入请求体、状态或日志。真实配置文件不进入提交。

### 5. 阅读入口和测试

建议依次阅读：

1. __main__.py：看入口怎样创建模型、工具、规则、记忆和 Agent。
2. models.py、service.py：理解任务、计划、候选产物和报告的边界。
3. manager.py、validation.py：看计划校验、依赖解锁、重规划和失效传播。
4. runtime/agent.py：看四阶段怎样切换，什么条件才能完成。
5. runtime/execution.py、control.py：看原生工具协议、共享预算和去重。
6. verification.py 和测试：看验收如何发现问题并阻止假完成。

```bash
# 常规回归，不下载模型，不请求真实生成模型
.venv/bin/python -m unittest discover -s full_agent/tests -v

# 准备本地 BGE 缓存后，包含真实记忆向量集成测试
RUN_LOCAL_EMBEDDING_TESTS=1 .venv/bin/python -m unittest discover -s full_agent/tests -v
```

加入 Runtime 持久化、自动记忆、Skill、评估、上下文压缩校准和可靠性增量后，当前全工程共 189 项测试。
覆盖依赖检查、重规划与结果失效、步骤/全局修复、最终复查、旧报告拒绝、工具权限、预算、
重复失败、保存失败不重放、SQLite 恢复、失效租约、非幂等副作用、协作取消及真实 SDK 的本地模拟 HTTP 序列化。
本次没有调用真实付费生成模型；真实模型模式保留为显式入口。

# Skill System 整体设计说明

Skill System 把一类任务的领域知识、工作流程、工具边界、输出契约和验收规则封装成可复用技能。
Tool 负责一次原子操作，Skill 负责说明一类任务应该怎样组合和使用这些工具。

## 当前实现

- `SkillLoader` 解析 `SKILL.md` 的 YAML front matter，并按固定 Markdown 区块提取核心方法。
- `SkillRegistry` 按 `name@version` 注册技能，同时记录 SKILL.md 原始内容 SHA-256。
- `RuleSkillSelector` 使用触发词、名称、标签和描述进行确定性匹配，不消耗模型调用。
- `SkillBinder` 将技能工具、当前步骤工具和执行器权限取交集，生成受控 `SkillBinding`。
- `SkillManager` 提供发现、解析、绑定和资源按需加载的统一入口。
- `ModelStepExecutor` 在每步执行前绑定技能，只注入核心区块和输出 schema；示例作为可选上下文项，大资料通过 `load_resource()` 延迟读取。

## 渐进加载

1. 规划前只读取 `SkillSummary`：名称、版本、描述、标签、触发词和工具。
2. 选择技能后，只把 Role、Required Workflow、Output Contract、Constraints 和输出 schema 放入当前步骤 instructions。
3. Examples 作为可选 `ContextItem`，由 ContextSystem 根据预算决定是否保留。
4. Resources 默认不进入上下文，需要时通过 `SkillManager.load_resource()` 读取。
5. 技能版本和内容摘要写入 `AgentState.skill_bindings`；恢复任务必须找到同一版本和相同摘要。

## `SKILL.md` 格式

front matter 支持：

| 字段 | 作用 |
| --- | --- |
| `name` / `version` | 技能身份和语义版本 |
| `description` | 技能选择摘要 |
| `tags` / `triggers` | 规则匹配 |
| `tools` | 技能最多可请求的工具 |
| `required_tools` | 当前步骤必须提供的工具 |
| `permissions` | 技能允许使用的权限类别 |
| `input_schema` | 技能输入说明 |
| `output_schema` | 模型产物 JSON Schema |
| `output_mode` | `text` 或 `json` |
| `completion_checks` | 交给独立 VerificationSystem 的规则 ID |
| `resources` | 可延迟读取的技能目录内资源 |

正文必须包含以下二级标题：

```text
## Role
## Required Workflow
## Output Contract
## Constraints
```

可选的 `## Examples` 会作为低优先级资料进入上下文。`## References` 不自动读取，应将可加载文件列在 front matter 的 `resources` 中。

## 工具和权限

技能只能收窄执行范围：

```text
实际工具 = Skill.tools
          ∩ 当前步骤 required_tools
          ∩ ToolExecutor 已授权工具
          ∩ Skill.permissions
```

`required_tools` 没有全部保留时，绑定直接失败。技能不能扩大用户权限，也不能绕过 ToolPolicy、审批或 Runtime 预算。
`completion_checks` 中的规则必须已经进入当前 `PlanStep.completion_criteria`，否则绑定失败；技能不能绕开独立验收。

## 恢复和版本

步骤第一次执行时，Runtime 记录所选技能引用。之后修复、恢复和重试继续使用同一 `name@version@sha256`。
如果注册表中找不到该版本，或 SKILL.md 内容发生变化，系统明确失败，不会静默切换到最新版本。

## 阅读顺序

1. `models.py`：技能摘要、版本引用、核心区块、绑定和输出校验。
2. `loader.py`：YAML front matter 与固定 Markdown 区块解析。
3. `registry.py`：注册、版本选择和内容摘要校验。
4. `selector.py`：确定性技能发现。
5. `binder.py`：工具权限交集和核心指令组装。
6. `manager.py`：对外发现、绑定和资源读取入口。
7. `runtime/execution.py`：技能如何接入每轮模型请求。

## 离线演示

```bash
.venv/bin/python -m full_agent.skill_system
```

演示不会调用模型，只会加载技能、匹配任务、生成受控绑定、校验示例输出并读取一个延迟资源。

# Evaluation System 离线评估与回归

## 这个系统做什么

Evaluation System 用固定任务集运行完整 Agent，并把运行结果与本项目的明确期望比较。
它评估的是当前工程在固定场景上的状态、产物、修复/重规划次数和资源使用，不代表模型在任意任务上的能力。

```text
EvaluationCase + EvaluationExpectation
                  |
          Agent Runner（离线脚本或真实模型）
                  |
              AgentState
                  |
    状态 / 最终产物 / 调用次数 / transitions / usage
                  |
         EvaluationResult -> SuiteResult
                  |
         baseline compare -> RegressionReport
```

## 设计边界

- 评估器自身不请求模型；模型调用由注入的 runner 决定。
- 默认回归套件使用脚本模型、真实工具和验证器，不产生 API 费用。
- 任务是否成功仍由 Agent 的独立验收状态决定；评估器不根据文本相似度伪造正确性。
- token 数据来自 Runtime 保存的 Responses usage；服务未返回 usage 时明确保持为 0，不估算成真实值。
- RAG 命中率必须基于固定 evidence ID 或人工标注计算，不使用无标签的模糊相似度。

## 核心类

| 类 | 作用 |
| --- | --- |
| `EvaluationCase` | 固定目标、验收规则和期望 |
| `EvaluationExpectation` | 状态、停止原因、最终答案、transitions 和调用次数边界 |
| `EvaluationRunner` | 运行单个场景、批量套件和故障关闭 |
| `EvaluationMetrics` | 模型/工具/修复/重规划次数、耗时和 token |
| `EvaluationResult` | 单个场景的通过/失败及具体断言 |
| `EvaluationSuite` / `SuiteResult` | 场景集合和通过率 |
| `RegressionReport` | 从 pass→fail、token 和延迟增长中识别回归 |

## 最小用法

```python
runner = EvaluationRunner(run_case)
result = runner.evaluate(case)
suite = runner.run_suite(EvaluationSuite("offline", cases))
regressions = runner.compare(baseline_suite, suite)
```

`run_case(case) -> AgentState` 由应用提供。它可以在离线模式创建脚本模型，也可以在单独的评测入口连接真实模型。

## 当前固定场景

测试覆盖成功、Build→Fix、Replan、预算耗尽和 SQLite 中间状态恢复。
其中恢复场景会保留已完成步骤，只执行剩余步骤，避免把“能重跑”误认为“正确恢复”。

```bash
.venv/bin/python -m unittest full_agent.tests.test_evaluation_system -v
```

## 阅读顺序

1. `models.py`：先看一个场景要声明哪些期望。
2. `runner.py`：看断言、资源指标和失败关闭。
3. `tests/test_evaluation_system.py`：看成功、修复、重规划、预算、恢复如何组装。

当前评估基线保存在调用方的测试或发布流程中，没有自动上传云端；后续接入持续集成时再增加稳定的 JSON 基线文件。

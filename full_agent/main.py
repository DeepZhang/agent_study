"""工程入口：查看模块状态或验证配置，不发起模型请求。"""

import argparse

from .config import load_config
from .application.cli import add_commands, execute


def main() -> None:
    parser = argparse.ArgumentParser(description="模块化 Agent 学习工程，逐个实现独立能力系统。")
    parser.add_argument("--check-config", action="store_true", help="检查根目录配置，不联网")
    add_commands(parser)
    args = parser.parse_args()

    if args.command:
        raise SystemExit(execute(args))

    if args.check_config:
        load_config()
        print("根目录配置检查通过（model、base_url、key），未发送 API 请求。")
        return

    print("full_agent：工具、记忆、技能、规划、RAG、上下文、Runtime、评估、Observability 与 Team 已实现。")
    print("完整单 Agent 场景：python3 -m full_agent demo --trace")
    print("完整多 Agent 场景：python3 -m full_agent team-demo --trace")
    print("真实模型学习计划：python3 -m full_agent run --live（先 profile 和 ingest）")
    print("工具系统离线演示：python3 -m full_agent.tool_system")
    print("记忆系统离线演示：python3 -m full_agent.memory_system")
    print("规划与四阶段闭环演示：python3 -m full_agent.planning_system")
    print("RAG 文档检索演示：python3 -m full_agent.rag_system")
    print("Skill 发现、绑定与校验演示：python3 -m full_agent.skill_system")
    print("上下文取舍演示：python3 -m full_agent.context_system")
    print("Observability 事件演示：python3 -m full_agent.observability")
    print("多 Agent 路由与消息协作演示：python3 -m full_agent.team_system")
    print("固定场景评估测试：python3 -m unittest full_agent.tests.test_evaluation_system")
    print("\n模块状态：")
    for package, purpose in (
        ("llm", "已实现：可选 Responses API 适配"),
        ("tool_system", "已完成：工具定义、注册、校验与执行"),
        ("context_system", "已实现：整组筛选、预算、可追溯摘要、usage 校准与快照"),
        ("memory_system", "已完成：SQLite 记忆、本地语义召回与受限自动记忆策略"),
        ("rag_system", "已实现：结构化切分、版本发布、混合检索、可追溯证据与只读工具"),
        ("skill_system", "已实现：清单解析、版本注册、规则选择、工具收窄与输出校验"),
        ("planning_system", "已实现：计划校验、依赖调度、重规划与独立验收"),
        ("runtime", "已实现：四阶段循环、SQLite 恢复、租约、副作用保护、取消与后台任务"),
        ("team_system", "已实现：能力路由、SQLite 消息租约、DAG 并发、隔离 Worker 和依赖产物"),
        ("evaluation_system", "已实现：固定场景断言、资源指标与基线回归"),
        ("observability", "已实现：脱敏 JSONL/内存事件、run/span/call 查询与执行轨迹"),
    ):
        print(f"  {package}: {purpose}")
    print("\n整体说明：full_agent/README.md")

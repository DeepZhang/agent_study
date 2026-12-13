"""工程入口：查看模块状态或验证配置，不发起模型请求。"""

import argparse

from .config import load_config


def main() -> None:
    parser = argparse.ArgumentParser(description="模块化 Agent 学习工程，逐个实现独立能力系统。")
    parser.add_argument("--check-config", action="store_true", help="检查根目录配置，不联网")
    args = parser.parse_args()

    if args.check_config:
        load_config()
        print("根目录配置检查通过（model、base_url、key），未发送 API 请求。")
        return

    print("full_agent：工具、记忆、规划、RAG、上下文与 Observability 已实现；基础 Harness 已接通。")
    print("工具系统离线演示：python3 -m full_agent.tool_system")
    print("记忆系统离线演示：python3 -m full_agent.memory_system")
    print("规划与四阶段闭环演示：python3 -m full_agent.planning_system")
    print("RAG 文档检索演示：python3 -m full_agent.rag_system")
    print("上下文取舍演示：python3 -m full_agent.context_system")
    print("Observability 事件演示：python3 -m full_agent.observability")
    print("\n模块状态：")
    for package, purpose in (
        ("llm", "已实现：可选 Responses API 适配"),
        ("tool_system", "已完成：工具定义、注册、校验与执行"),
        ("context_system", "已实现：整组筛选、预算、有损工具历史压缩、快照与统一模型入口"),
        ("memory_system", "已完成：SQLite 会话/工作记忆、版本化长期记忆与本地语义召回"),
        ("rag_system", "已实现：结构化切分、版本发布、混合检索、可追溯证据与只读工具"),
        ("planning_system", "已实现：计划校验、依赖调度、重规划与独立验收"),
        ("runtime", "已实现：Plan/Build/Verify/Fix、共享预算与进程内快照；跨进程恢复待实现"),
        ("observability", "已实现：脱敏 JSONL/内存事件、run/span/call 查询与执行轨迹"),
    ):
        print(f"  {package}: {purpose}")
    print("\n整体说明：full_agent/README.md")

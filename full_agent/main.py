"""骨架入口：只查看架构或验证配置，不发起模型请求。"""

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

    print("full_agent：tool_system、memory_system 已实现；完整 Agent Runtime 尚待接入。")
    print("工具系统离线演示：python3 -m full_agent.tool_system")
    print("记忆系统离线演示：python3 -m full_agent.memory_system")
    print("\n模块状态：")
    for package, purpose in (
        ("llm", "Responses API 模型访问"),
        ("tool_system", "已完成：工具定义、注册、校验与执行"),
        ("context_system", "上下文收集、筛选、压缩、组装与预算"),
        ("memory_system", "已完成：SQLite 会话/工作记忆、版本化长期记忆与本地语义召回"),
        ("rag_system", "文档导入、索引与证据检索"),
        ("planning_system", "任务规划、步骤评估与重规划"),
        ("runtime", "主循环、状态流转与检查点"),
        ("observability", "事件、请求快照与执行轨迹"),
    ):
        print(f"  {package}: {purpose}")
    print("\n整体说明：full_agent/README.md")

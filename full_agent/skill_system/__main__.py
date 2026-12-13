from full_agent.skill_system.factory import create_skill_manager
from full_agent.skill_system.models import SkillRef


def main() -> None:
    manager = create_skill_manager()
    print("已加载技能：")
    for summary in manager.registry.latest_summaries():
        print(f"- {summary.ref.name}@{summary.ref.version}: {summary.description}")

    task = "审查这个 Python 项目有没有安全问题"
    matches = manager.discover(task)
    print(f"\n任务：{task}")
    for match in matches:
        print(f"  匹配 {match.summary.ref.name}: score={match.score}, reasons={match.reasons}")
    if not matches:
        return

    ref = matches[0].summary.ref
    binding = manager.bind(
        ref,
        step_tools=["read"],
        available_tools={"read": "read_only"},
    )
    print(f"\n绑定 {binding.ref.name}@{binding.ref.version}")
    print("允许工具：", sorted(binding.tool_names))
    print("\n注入的核心指令：")
    print(binding.instructions)
    sample = '{"summary":"检查了入口文件。","findings":[]}'
    from jsonschema import Draft202012Validator

    binding.validate_output(sample, Draft202012Validator)
    print("\n示例输出通过技能 schema 校验。")

    if binding.resources:
        resource = manager.load_resource(ref, binding.resources[0].path)
        print(f"\n按需资源 {resource['path']} 已加载，字符数：{len(resource['content'])}")


if __name__ == "__main__":
    main()

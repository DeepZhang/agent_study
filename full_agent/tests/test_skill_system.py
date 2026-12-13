"""Skill 清单、选择、绑定、输出契约与 Runtime 接入测试。"""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import yaml
from jsonschema import Draft202012Validator

from full_agent.core.models import ExecutionContext
from full_agent.llm.client import ModelResponse
from full_agent.planning_system.errors import InvalidModelOutput
from full_agent.planning_system.models import Plan, PlanStep, TaskSpec
from full_agent.runtime.control import RunControl
from full_agent.runtime.execution import ModelStepExecutor, RESULT_SCHEMA
from full_agent.runtime.models import AgentState, RunLimits
from full_agent.runtime.serialization import state_from_dict, state_to_dict
from full_agent.skill_system.errors import (
    SkillManifestError,
    SkillPolicyError,
    SkillRegistryError,
)
from full_agent.skill_system.factory import create_skill_manager
from full_agent.skill_system.loader import SkillLoader
from full_agent.skill_system.manager import SkillManager
from full_agent.skill_system.models import SkillRef
from full_agent.skill_system.registry import SkillRegistry
from full_agent.tool_system.executor import ToolExecutor
from full_agent.tool_system.models import ToolSpec
from full_agent.tool_system.policy import ToolPolicy


def metadata(**overrides):
    value = {
        "name": "test_skill",
        "version": "1.0.0",
        "description": "测试代码审查技能",
        "tags": ["review", "python"],
        "triggers": ["审查代码", "security review"],
        "tools": ["read"],
        "required_tools": ["read"],
        "permissions": ["read_only"],
        "input_schema": {"type": "object"},
        "output_schema": {
            "type": "object",
            "required": ["summary"],
            "properties": {"summary": {"type": "string"}},
            "additionalProperties": False,
        },
        "output_mode": "json",
        "completion_checks": ["review_complete"],
    }
    value.update(overrides)
    return value


def skill_text(*, data=None, body=None, resources=True):
    data = data or metadata()
    if "resources" not in data and resources:
        data = {**data, "resources": ["references/checklist.md"]}
    default_body = """
# Test Skill

## Role
你是只读代码审查员。

## Required Workflow
1. 读取目标目录。
2. 检查输入和密钥处理。

## Output Contract
返回包含 summary 的 JSON。

## Constraints
只读取，不修改文件。

## Examples
{"summary":"检查完成。"}
"""
    return "---\n" + yaml.safe_dump(data, allow_unicode=True, sort_keys=False) + "---\n" + (body or default_body)


def write_skill(root: Path, text: str, directory: str = "skill", *, with_resource: bool = True):
    folder = root / directory
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(text, encoding="utf-8")
    if with_resource:
        (folder / "references").mkdir()
        (folder / "references" / "checklist.md").write_text("checklist", encoding="utf-8")
    return folder / "SKILL.md"


class SkillManifestTest(unittest.TestCase):
    def test_loader_extracts_core_sections_hash_and_lazy_resource(self):
        with TemporaryDirectory() as directory:
            path = write_skill(Path(directory), skill_text())
            manifest = SkillLoader().load(path)
            self.assertEqual(manifest.ref.name, "test_skill")
            self.assertIn("只读代码审查员", manifest.sections.role)
            self.assertIn("读取目标目录", manifest.sections.workflow)
            self.assertIn("summary", manifest.sections.output_contract)
            self.assertEqual(manifest.resources[0].path, "references/checklist.md")
            self.assertEqual(len(manifest.ref.content_hash), 64)
            self.assertNotIn("checklist", manifest.sections.core_markdown())

    def test_loader_rejects_missing_section_unknown_field_and_resource_escape(self):
        with TemporaryDirectory() as directory:
            broken_body = """
## Role
role
## Required Workflow
workflow
## Output Contract
output
"""
            path = write_skill(Path(directory), skill_text(body=broken_body), "missing")
            with self.assertRaises(SkillManifestError):
                SkillLoader().load(path)

        with TemporaryDirectory() as directory:
            path = write_skill(Path(directory), skill_text(data=metadata(unknown="x")))
            with self.assertRaises(SkillManifestError):
                SkillLoader().load(path)

        with TemporaryDirectory() as directory:
            path = write_skill(
                Path(directory),
                skill_text(data=metadata(resources=["../escape.md"])),
                with_resource=False,
            )
            with self.assertRaises(SkillManifestError):
                SkillLoader().load(path)

    def test_loader_rejects_required_tool_outside_allowlist(self):
        with TemporaryDirectory() as directory:
            path = write_skill(Path(directory), skill_text(
                data=metadata(tools=["read"], required_tools=["shell"])
            ))
            with self.assertRaises(SkillManifestError):
                SkillLoader().load(path)


class SkillRegistryAndSelectorTest(unittest.TestCase):
    def test_registry_resolves_exact_version_hash_and_selects_latest(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_skill(root, skill_text(data=metadata(version="1.0.0")), "v1")
            write_skill(root, skill_text(data=metadata(version="1.2.0")), "v2")
            registry = SkillRegistry()
            loaded = registry.load_directory(root)
            v1_ref = next(item.ref for item in loaded if item.ref.version == "1.0.0")
            latest = registry.resolve_name("test_skill")
            self.assertEqual(latest.ref.version, "1.2.0")
            exact = registry.resolve(v1_ref)
            self.assertEqual(exact.ref.version, "1.0.0")
            with self.assertRaises(SkillRegistryError):
                registry.resolve(SkillRef("test_skill", "1.0.0", "0" * 64))
            with self.assertRaises(SkillRegistryError):
                registry.resolve(SkillRef("test_skill", "9.9.9", latest.ref.content_hash))

    def test_duplicate_manifest_and_empty_directory_fail_closed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = write_skill(root, skill_text(), "one")
            registry = SkillRegistry()
            manifest = registry.loader.load(path)
            registry.register(manifest)
            with self.assertRaises(SkillRegistryError):
                registry.register(manifest)
            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(SkillRegistryError):
                SkillRegistry().load_directory(empty)

    def test_selector_uses_triggers_tags_and_description_deterministically(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_skill(root, skill_text(), "review")
            write_skill(root, skill_text(data=metadata(
                name="report_writer",
                description="把资料整理成报告",
                tags=["report"],
                triggers=["写报告"],
                tools=[],
                required_tools=[],
                completion_checks=["report_complete"],
            )), "report")
            manager = SkillManager.from_directory(root)
            matches = manager.discover("请审查代码里的安全问题")
            self.assertEqual(matches[0].summary.ref.name, "test_skill")
            self.assertIn("trigger:审查代码", matches[0].reasons)
            self.assertTrue(matches[0].reasons)
            self.assertEqual(manager.discover("完全不同的话题"), [])


class SkillBinderTest(unittest.TestCase):
    def manifest(self):
        with TemporaryDirectory() as directory:
            path = write_skill(Path(directory), skill_text())
            return SkillLoader().load(path)

    def test_binding_intersects_step_tools_and_permissions(self):
        manifest = replace(
            self.manifest(),
            tools=("read", "write", "calculate"),
            required_tools=("read",),
            permissions=("read_only", "write"),
        )
        manager = SkillManager(SkillRegistry())
        manager.registry.register(manifest)
        binding = manager.bind(
            manifest.ref,
            step_tools=["read", "write", "calculate"],
            available_tools={"read": "read_only", "write": "write", "calculate": "read_only"},
            allowed_permissions={"read_only"},
        )
        self.assertEqual(binding.tool_names, frozenset({"read", "calculate"}))
        self.assertIn("# Active Skill", binding.instructions)
        self.assertNotIn("Examples", binding.instructions)
        self.assertIn("只读代码审查员", binding.instructions)

    def test_required_tool_missing_or_permission_denied_fails_binding(self):
        manifest = self.manifest()
        manager = SkillManager(SkillRegistry())
        manager.registry.register(manifest)
        with self.assertRaises(SkillPolicyError):
            manager.bind(
                manifest.ref,
                step_tools=[],
                available_tools={"read": "read_only"},
            )
        with self.assertRaises(SkillPolicyError):
            manager.bind(
                manifest.ref,
                step_tools=["read"],
                available_tools={"read": "read_only"},
                allowed_permissions={"write"},
            )

    def test_output_contract_accepts_only_matching_json(self):
        manifest = self.manifest()
        manager = SkillManager(SkillRegistry())
        manager.registry.register(manifest)
        binding = manager.bind(
            manifest.ref,
            step_tools=["read"],
            available_tools={"read": "read_only"},
        )
        self.assertEqual(
            binding.validate_output('{"summary":"ok"}', Draft202012Validator),
            {"summary": "ok"},
        )
        for value in ('{"other":1}', "not-json", '{"summary":1}'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                binding.validate_output(value, Draft202012Validator)

    def test_resource_is_loaded_only_after_explicit_request(self):
        with TemporaryDirectory() as directory:
            path = write_skill(Path(directory), skill_text())
            manager = SkillManager.from_directory(Path(directory))
            ref = manager.registry.resolve_name("test_skill").ref
            binding = manager.bind(
                ref,
                step_tools=["read"],
                available_tools={"read": "read_only"},
            )
            self.assertNotIn("checklist", binding.instructions)
            resource = manager.load_resource(ref, "references/checklist.md")
            self.assertEqual(resource["content"], "checklist")
            with self.assertRaises(SkillManifestError):
                manager.load_resource(ref, "../SKILL.md")


class ScriptedModel:
    model = "scripted-model"

    def __init__(self, content):
        self.content = content
        self.requests = []

    def respond(self, request):
        self.requests.append(deepcopy(request))
        return ModelResponse("completed", text=json.dumps({
            "action": "verify",
            "content": self.content,
            "reason": "",
            "invalidated_step_ids": [],
        }))


def read_tools():
    tools = ToolExecutor(policy=ToolPolicy(
        allowed_tools=frozenset({"read", "write"}),
        allowed_permissions=frozenset({"read_only", "write"}),
    ))
    tools.register(ToolSpec(
        "read",
        "读取目录或文本文件",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        permission="read_only",
        idempotent=True,
    ), lambda path: "file")
    tools.register(ToolSpec(
        "write",
        "写入文本文件",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        permission="write",
    ), lambda path, content: {"path": path, "content": content})
    return tools


class SkillRuntimeIntegrationTest(unittest.TestCase):
    def test_model_executor_injects_skill_pins_version_and_validates_output(self):
        manager = create_skill_manager()
        model = ScriptedModel('{"summary":"检查完成。","findings":[]}')
        task = TaskSpec("审查这个 Python 项目有没有安全问题", ("task_ok",))
        step = PlanStep("review", "审查代码", ["code_review_complete"],
                        required_tools=["read", "write"])
        plan = Plan(task.goal, steps=[step])
        state = AgentState(ExecutionContext("user", "session", "run"), task)
        control = RunControl(state, RunLimits())
        result = ModelStepExecutor(model, read_tools(), skills=manager).execute(
            task,
            plan,
            step,
            {},
            phase="build",
            feedback=None,
            previous_attempt=None,
            context=state.context,
            control=control,
        )
        self.assertEqual(json.loads(result.content)["findings"], [])
        self.assertIn("# Active Skill: code_review@1.0.0", model.requests[0]["instructions"])
        self.assertIn("Output Schema", model.requests[0]["instructions"])
        self.assertEqual([tool["name"] for tool in model.requests[0]["tools"]], ["read"])
        self.assertEqual(len(state.skill_bindings), 1)
        binding = state.skill_bindings["1:review"]
        self.assertEqual(binding["ref"]["name"], "code_review")
        self.assertEqual(len(binding["ref"]["content_hash"]), 64)
        self.assertTrue(any(item["type"] == "skill_bound" for item in state.history))

    def test_invalid_skill_output_fails_before_parent_verification(self):
        manager = create_skill_manager()
        model = ScriptedModel('{"unexpected":true}')
        task = TaskSpec("审查这个 Python 项目有没有安全问题", ("task_ok",))
        step = PlanStep("review", "审查代码", ["code_review_complete"],
                        required_tools=["read"])
        state = AgentState(ExecutionContext("user", "session", "run"), task)
        with self.assertRaises(InvalidModelOutput):
            ModelStepExecutor(model, read_tools(), skills=manager).execute(
                task,
                Plan(task.goal, steps=[step]),
                step,
                {},
                phase="build",
                feedback=None,
                previous_attempt=None,
                context=state.context,
                control=RunControl(state, RunLimits()),
            )

    def test_resume_rejects_changed_skill_content_hash(self):
        manager = create_skill_manager()
        task = TaskSpec("审查这个 Python 项目有没有安全问题", ("task_ok",))
        step = PlanStep("review", "审查代码", ["code_review_complete"],
                        required_tools=["read"])
        state = AgentState(ExecutionContext("user", "session", "run"), task)
        state.skill_bindings["1:review"] = {
            "ref": {
                "name": "code_review",
                "version": "1.0.0",
                "content_hash": "0" * 64,
            },
            "plan_revision": 1,
            "step_id": "review",
        }
        with self.assertRaises(SkillRegistryError):
            ModelStepExecutor(
                ScriptedModel('{"summary":"ok","findings":[]}'),
                read_tools(),
                skills=manager,
            ).execute(
                task,
                Plan(task.goal, steps=[step]),
                step,
                {},
                phase="fix",
                feedback=None,
                previous_attempt=None,
                context=state.context,
                control=RunControl(state, RunLimits()),
            )

    def test_skill_completion_check_must_be_part_of_the_plan_step(self):
        manager = create_skill_manager()
        task = TaskSpec("审查这个 Python 项目有没有安全问题", ("task_ok",))
        step = PlanStep("review", "审查代码", ["step_ok"], required_tools=["read"])
        state = AgentState(ExecutionContext("user", "session", "run"), task)
        with self.assertRaises(SkillPolicyError):
            ModelStepExecutor(
                ScriptedModel('{"summary":"ok","findings":[]}'),
                read_tools(),
                skills=manager,
            ).execute(
                task,
                Plan(task.goal, steps=[step]),
                step,
                {},
                phase="build",
                feedback=None,
                previous_attempt=None,
                context=state.context,
                control=RunControl(state, RunLimits()),
            )

    def test_skill_binding_survives_checkpoint_serialization(self):
        state = AgentState(
            ExecutionContext("user", "session", "run"),
            TaskSpec("审查代码", ("task_ok",)),
        )
        state.skill_bindings["1:review"] = {
            "ref": {
                "name": "code_review",
                "version": "1.0.0",
                "content_hash": "a" * 64,
            },
            "plan_revision": 1,
            "step_id": "review",
        }
        loaded = state_from_dict(state_to_dict(state))
        self.assertEqual(loaded.skill_bindings, state.skill_bindings)


if __name__ == "__main__":
    unittest.main()

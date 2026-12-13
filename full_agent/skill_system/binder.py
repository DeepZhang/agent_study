import json
from typing import Mapping

from .errors import SkillPolicyError
from .models import SkillBinding, SkillManifest, SkillRef


class SkillBinder:
    def bind(
        self,
        manifest: SkillManifest,
        *,
        step_tools: list[str] | tuple[str, ...] | set[str],
        available_tools: Mapping[str, str],
        allowed_permissions: set[str] | frozenset[str] | None = None,
    ) -> SkillBinding:
        if not isinstance(manifest, SkillManifest):
            raise TypeError("绑定输入必须是 SkillManifest")
        step_names = set(step_tools)
        host_permissions = (
            frozenset(allowed_permissions)
            if allowed_permissions is not None
            else frozenset(available_tools.values())
        )
        permissions = frozenset(manifest.permissions) & host_permissions
        effective = frozenset(
            name
            for name in manifest.tools
            if name in step_names
            and name in available_tools
            and available_tools[name] in permissions
        )
        missing = set(manifest.required_tools) - effective
        if missing:
            raise SkillPolicyError(
                "当前步骤缺少技能必需工具或权限：" + ", ".join(sorted(missing))
            )
        instructions = (
            f"# Active Skill: {manifest.ref.name}@{manifest.ref.version}\n\n"
            f"{manifest.sections.core_markdown()}\n\n"
            f"## Output Schema\n"
            f"```json\n{json.dumps(manifest.output_schema, ensure_ascii=False, sort_keys=True)}\n```"
        )
        return SkillBinding(
            ref=SkillRef(
                manifest.ref.name,
                manifest.ref.version,
                manifest.ref.content_hash,
            ),
            instructions=instructions,
            tool_names=effective,
            permissions=permissions,
            output_mode=manifest.output_mode,
            output_schema=manifest.output_schema,
            completion_checks=manifest.completion_checks,
            examples=manifest.sections.examples,
            resources=manifest.resources,
        )

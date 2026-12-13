from hashlib import sha256
from pathlib import Path
import re
from typing import Any

from jsonschema import Draft202012Validator

from .errors import SkillManifestError
from .models import SkillManifest, SkillRef, SkillResource, SkillSections

try:
    import yaml
except ImportError:  # pragma: no cover - requirements declares the dependency
    yaml = None


_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n(.*)\Z", re.DOTALL)
_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_SECTION_NAMES = {
    "role": "role",
    "required workflow": "workflow",
    "output contract": "output_contract",
    "constraints": "constraints",
    "examples": "examples",
}
_META_FIELDS = {
    "name", "version", "description", "tags", "triggers", "tools",
    "required_tools", "permissions", "input_schema", "output_schema",
    "output_mode", "completion_checks", "resources",
}


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SkillManifestError(f"{field} 必须为非空字符串")
    return value.strip()


def _strings(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise SkillManifestError(f"{field} 必须为字符串列表")
    result = []
    for item in value:
        text = _string(item, field)
        if text in result:
            raise SkillManifestError(f"{field} 不能包含重复项")
        result.append(text)
    return tuple(result)


def _schema(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SkillManifestError(f"{field} 必须为 JSON Schema 对象")
    try:
        Draft202012Validator.check_schema(value)
    except Exception as error:
        raise SkillManifestError(f"{field} 不是有效的 JSON Schema") from error
    return value


def _sections(body: str) -> SkillSections:
    matches = list(_HEADING.finditer(body))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        heading = match.group(1).strip().casefold()
        key = _SECTION_NAMES.get(heading)
        if key is None:
            continue
        if key in sections:
            raise SkillManifestError(f"技能区块重复：{match.group(1)}")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        value = body[match.end():end].strip()
        if not value:
            raise SkillManifestError(f"技能区块不能为空：{match.group(1)}")
        sections[key] = value
    missing = [name for name in ("role", "workflow", "output_contract", "constraints") if name not in sections]
    if missing:
        raise SkillManifestError("SKILL.md 缺少必需区块：" + ", ".join(missing))
    return SkillSections(
        role=sections["role"],
        workflow=sections["workflow"],
        output_contract=sections["output_contract"],
        constraints=sections["constraints"],
        examples=sections.get("examples"),
    )


class SkillLoader:
    def __init__(self, *, max_bytes: int = 262144):
        if type(max_bytes) is not int or max_bytes < 1024:
            raise ValueError("技能文件大小限制必须为至少 1024 字节")
        self.max_bytes = max_bytes

    def load(self, path: str | Path) -> SkillManifest:
        source = Path(path)
        if source.name != "SKILL.md":
            raise SkillManifestError("技能入口文件名必须是 SKILL.md")
        try:
            raw = source.read_bytes()
        except OSError as error:
            raise SkillManifestError(f"无法读取技能文件：{source}") from error
        if len(raw) > self.max_bytes:
            raise SkillManifestError("SKILL.md 超过大小限制")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise SkillManifestError("SKILL.md 必须使用 UTF-8") from error
        match = _FRONT_MATTER.fullmatch(text)
        if match is None:
            raise SkillManifestError("SKILL.md 必须包含 YAML front matter 和正文")
        if yaml is None:
            raise SkillManifestError("缺少 PyYAML，无法解析 SKILL.md")
        try:
            metadata = yaml.safe_load(match.group(1))
        except yaml.YAMLError as error:
            raise SkillManifestError("SKILL.md front matter 不是有效 YAML") from error
        if not isinstance(metadata, dict):
            raise SkillManifestError("SKILL.md front matter 必须为对象")
        unknown = set(metadata) - _META_FIELDS
        if unknown:
            raise SkillManifestError("未知技能元数据字段：" + ", ".join(sorted(unknown)))
        name = _string(metadata.get("name"), "name")
        version = _string(metadata.get("version"), "version")
        content_hash = sha256(raw).hexdigest()
        try:
            ref = SkillRef(name, version, content_hash)
        except ValueError as error:
            raise SkillManifestError(str(error)) from error
        description = _string(metadata.get("description"), "description")
        tools = _strings(metadata.get("tools"), "tools")
        required_tools = _strings(metadata.get("required_tools"), "required_tools")
        if not set(required_tools) <= set(tools):
            raise SkillManifestError("required_tools 必须包含在 tools 中")
        permissions = _strings(metadata.get("permissions"), "permissions")
        if not permissions:
            raise SkillManifestError("permissions 至少包含一个权限类别")
        output_mode = metadata.get("output_mode", "text")
        if output_mode not in ("text", "json"):
            raise SkillManifestError("output_mode 只能是 text 或 json")
        resources = []
        root = source.parent.resolve()
        for value in _strings(metadata.get("resources"), "resources"):
            relative = Path(value)
            if relative.is_absolute() or ".." in relative.parts:
                raise SkillManifestError("技能资源路径必须位于技能目录内")
            target = (root / relative).resolve()
            if root not in target.parents or not target.is_file():
                raise SkillManifestError(f"技能资源不存在或越界：{value}")
            resources.append(SkillResource(relative.as_posix()))
        completion_checks = _strings(metadata.get("completion_checks"), "completion_checks")
        if not completion_checks:
            raise SkillManifestError("completion_checks 至少包含一条验收规则")
        return SkillManifest(
            ref=ref,
            description=description,
            tags=_strings(metadata.get("tags"), "tags"),
            triggers=_strings(metadata.get("triggers"), "triggers"),
            tools=tools,
            required_tools=required_tools,
            permissions=permissions,
            input_schema=_schema(metadata.get("input_schema", {"type": "object"}), "input_schema"),
            output_schema=_schema(metadata.get("output_schema"), "output_schema"),
            output_mode=output_mode,
            completion_checks=completion_checks,
            sections=_sections(match.group(2)),
            resources=tuple(resources),
            source_path=str(source.resolve()),
        )

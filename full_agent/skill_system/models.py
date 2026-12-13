from dataclasses import asdict, dataclass, field
import json
import re
from typing import Any


_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_VERSION = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
_HASH = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class SkillRef:
    name: str
    version: str
    content_hash: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("技能名称只能包含小写字母、数字、下划线和连字符")
        if not isinstance(self.version, str) or not _VERSION.fullmatch(self.version):
            raise ValueError("技能版本必须使用 semantic version，例如 1.0.0")
        if not isinstance(self.content_hash, str) or not _HASH.fullmatch(self.content_hash):
            raise ValueError("技能内容摘要必须是 SHA-256")

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SkillRef":
        if not isinstance(data, dict):
            raise ValueError("技能引用必须是对象")
        return cls(data.get("name"), data.get("version"), data.get("content_hash"))


@dataclass(frozen=True)
class SkillSections:
    role: str
    workflow: str
    output_contract: str
    constraints: str
    examples: str | None = None

    def core_markdown(self) -> str:
        parts = (
            ("Role", self.role),
            ("Required Workflow", self.workflow),
            ("Output Contract", self.output_contract),
            ("Constraints", self.constraints),
        )
        return "\n\n".join(f"## {name}\n{value}" for name, value in parts)


@dataclass(frozen=True)
class SkillResource:
    path: str
    title: str | None = None


@dataclass(frozen=True)
class SkillManifest:
    ref: SkillRef
    description: str
    tags: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ("read_only",)
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    output_mode: str = "text"
    completion_checks: tuple[str, ...] = ()
    sections: SkillSections = field(default_factory=lambda: SkillSections("", "", "", ""))
    resources: tuple[SkillResource, ...] = ()
    source_path: str = ""

    @property
    def summary(self) -> "SkillSummary":
        return SkillSummary(
            ref=self.ref,
            description=self.description,
            tags=self.tags,
            triggers=self.triggers,
            tools=self.tools,
        )


@dataclass(frozen=True)
class SkillSummary:
    ref: SkillRef
    description: str
    tags: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.ref.name,
            "version": self.ref.version,
            "content_hash": self.ref.content_hash,
            "description": self.description,
            "tags": list(self.tags),
            "triggers": list(self.triggers),
            "tools": list(self.tools),
        }


@dataclass(frozen=True)
class SkillMatch:
    summary: SkillSummary
    score: int
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class SkillBinding:
    ref: SkillRef
    instructions: str
    tool_names: frozenset[str]
    permissions: frozenset[str]
    output_mode: str
    output_schema: dict[str, Any]
    completion_checks: tuple[str, ...]
    examples: str | None = None
    resources: tuple[SkillResource, ...] = ()

    def parse_output(self, text: str) -> Any:
        if self.output_mode == "text":
            return text
        if not isinstance(text, str):
            raise ValueError("技能输出必须是 JSON 文本")
        try:
            return json.loads(text)
        except (ValueError, TypeError, RecursionError) as error:
            raise ValueError("技能输出不是有效 JSON") from error

    def validate_output(self, text: str, validator_type) -> Any:
        value = self.parse_output(text)
        errors = sorted(
            validator_type(self.output_schema).iter_errors(value),
            key=lambda error: list(error.absolute_path),
        )
        if errors:
            path = ".".join(str(part) for part in errors[0].absolute_path) or "$"
            raise ValueError(f"技能输出不符合 schema：{path}")
        return value

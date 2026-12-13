from pathlib import Path
from typing import Any, Mapping

from .binder import SkillBinder
from .errors import SkillManifestError
from .models import SkillBinding, SkillMatch, SkillRef
from .registry import SkillRegistry
from .selector import RuleSkillSelector


class SkillManager:
    def __init__(self, registry: SkillRegistry, *, selector: RuleSkillSelector | None = None,
                 binder: SkillBinder | None = None, max_resource_bytes: int = 131072):
        if type(max_resource_bytes) is not int or max_resource_bytes < 1:
            raise ValueError("技能资源大小限制必须为正整数")
        self.registry = registry
        self.selector = selector or RuleSkillSelector()
        self.binder = binder or SkillBinder()
        self.max_resource_bytes = max_resource_bytes

    @classmethod
    def from_directory(cls, directory: str | Path) -> "SkillManager":
        registry = SkillRegistry()
        registry.load_directory(directory)
        return cls(registry)

    def discover(self, task: str, *, limit: int = 3) -> list[SkillMatch]:
        return self.selector.select(task, self.registry.latest_summaries(), limit=limit)

    def resolve(self, ref: SkillRef):
        return self.registry.resolve(ref)

    def bind(
        self,
        ref: SkillRef,
        *,
        step_tools,
        available_tools: Mapping[str, str],
        allowed_permissions=None,
    ) -> SkillBinding:
        return self.binder.bind(
            self.resolve(ref),
            step_tools=step_tools,
            available_tools=available_tools,
            allowed_permissions=allowed_permissions,
        )

    def load_resource(self, ref: SkillRef, path: str) -> dict[str, Any]:
        manifest = self.resolve(ref)
        resource = next((item for item in manifest.resources if item.path == path), None)
        if resource is None:
            raise SkillManifestError("技能资源未在 manifest 中声明")
        target = (Path(manifest.source_path).parent / resource.path).resolve()
        root = Path(manifest.source_path).parent.resolve()
        if root not in target.parents or not target.is_file():
            raise SkillManifestError("技能资源不存在或越界")
        raw = target.read_bytes()
        if len(raw) > self.max_resource_bytes:
            raise SkillManifestError("技能资源超过大小限制")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise SkillManifestError("技能资源必须使用 UTF-8") from error
        return {
            "skill": ref.to_dict(),
            "path": resource.path,
            "title": resource.title,
            "content": content,
        }

    def catalog(self) -> list[dict[str, Any]]:
        return [summary.to_dict() for summary in self.registry.latest_summaries()]

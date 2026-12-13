from pathlib import Path
from typing import Any, Mapping, Protocol

from .models import SkillBinding, SkillManifest, SkillMatch, SkillRef


class SkillService(Protocol):
    def discover(self, task: str, *, limit: int = 3) -> list[SkillMatch]: ...

    def resolve(self, ref: SkillRef) -> SkillManifest: ...

    def bind(
        self,
        ref: SkillRef,
        *,
        step_tools: list[str] | tuple[str, ...] | set[str],
        available_tools: Mapping[str, str],
        allowed_permissions: set[str] | frozenset[str] | None = None,
    ) -> SkillBinding: ...

    def load_resource(self, ref: SkillRef, path: str) -> dict[str, Any]: ...

    def catalog(self) -> list[dict[str, Any]]: ...

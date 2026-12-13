from pathlib import Path

from .manager import SkillManager
from .registry import SkillRegistry


def create_skill_manager(directory: str | Path | None = None) -> SkillManager:
    root = Path(directory) if directory is not None else Path(__file__).resolve().parent.parent / "skills"
    registry = SkillRegistry()
    registry.load_directory(root)
    return SkillManager(registry)

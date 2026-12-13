from pathlib import Path
import re
from threading import RLock

from .errors import SkillRegistryError
from .loader import SkillLoader
from .models import SkillManifest, SkillRef, SkillSummary


def _version_key(version: str):
    match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?",
        version,
    )
    if match is None:
        raise ValueError("无效技能版本")
    major, minor, patch, prerelease = match.groups()
    return int(major), int(minor), int(patch), prerelease is None, prerelease or ""


class SkillRegistry:
    def __init__(self, loader: SkillLoader | None = None):
        self.loader = loader or SkillLoader()
        self._skills: dict[str, dict[str, SkillManifest]] = {}
        self._lock = RLock()

    def register(self, manifest: SkillManifest) -> None:
        if not isinstance(manifest, SkillManifest):
            raise TypeError("只能注册 SkillManifest")
        with self._lock:
            versions = self._skills.setdefault(manifest.ref.name, {})
            if manifest.ref.version in versions:
                raise SkillRegistryError(
                    f"技能版本重复：{manifest.ref.name}@{manifest.ref.version}"
                )
            versions[manifest.ref.version] = manifest

    def load_directory(self, directory: str | Path) -> list[SkillManifest]:
        root = Path(directory)
        if not root.is_dir():
            raise SkillRegistryError(f"技能目录不存在：{root}")
        loaded = []
        for path in sorted(root.glob("*/SKILL.md")):
            manifest = self.loader.load(path)
            self.register(manifest)
            loaded.append(manifest)
        if not loaded:
            raise SkillRegistryError("技能目录中没有找到 */SKILL.md")
        return loaded

    def resolve(self, ref: SkillRef) -> SkillManifest:
        with self._lock:
            manifest = self._skills.get(ref.name, {}).get(ref.version)
        if manifest is None:
            raise SkillRegistryError(f"技能版本未注册：{ref.name}@{ref.version}")
        if manifest.ref.content_hash != ref.content_hash:
            raise SkillRegistryError("技能内容与任务记录的版本摘要不一致")
        return manifest

    def resolve_name(self, name: str, version: str | None = None) -> SkillManifest:
        with self._lock:
            versions = self._skills.get(name)
            if not versions:
                raise SkillRegistryError(f"技能未注册：{name}")
            selected = version or max(versions, key=_version_key)
            manifest = versions.get(selected)
        if manifest is None:
            raise SkillRegistryError(f"技能版本未注册：{name}@{selected}")
        return manifest

    def latest_summaries(self) -> list[SkillSummary]:
        with self._lock:
            manifests = [
                versions[max(versions, key=_version_key)]
                for versions in self._skills.values()
                if versions
            ]
        return sorted((item.summary for item in manifests), key=lambda value: value.ref.name)

    def all_summaries(self) -> list[SkillSummary]:
        with self._lock:
            manifests = [
                manifest
                for versions in self._skills.values()
                for manifest in versions.values()
            ]
        return sorted(
            (item.summary for item in manifests),
            key=lambda value: (value.ref.name, _version_key(value.ref.version)),
        )

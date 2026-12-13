"""只向子任务传直接依赖的产物预览；完整内容经受限工具分段读取。"""

import json

from ..context_system.models import ContextItem
from ..core.models import SourceRef
from ..tool_system.models import ToolSpec


DEPENDENCY_TOOL = ToolSpec(
    "read_team_artifact", "读取当前子任务直接依赖的已验证产物，支持字符偏移分页。",
    {"type": "object", "properties": {
        "artifact_id": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 6000},
    }, "required": ["artifact_id"], "additionalProperties": False},
    idempotent=True,
)


class DependencyContext:
    def __init__(self, store, team_id, task, max_chars):
        self.store, self.team_id = store, team_id
        rows = {row["task_id"]: row for row in store.tasks(team_id)}
        self.references = {}
        self.items = []
        # 每个依赖获得同等预览空间，正文始终保留于不可变产物库。
        preview_limit = max_chars // max(1, len(task.depends_on))
        for dependency in task.depends_on:
            row = rows[dependency]
            if row["status"] != "completed":
                raise ValueError("依赖尚未验收")
            result = json.loads(row["result"])
            reference = result["artifact"]
            artifact_id = reference["artifact_id"]
            artifact = store.artifact(team_id, artifact_id)
            if reference["sha256"] != artifact["sha256"]:
                raise ValueError("依赖版本不匹配")
            self.references[artifact_id] = reference["sha256"]
            content = artifact["content"]
            self.items.append(ContextItem(
                item_id="team-dependency:" + dependency, kind="dependency",
                content={"task_id": dependency, "artifact_id": artifact_id,
                         "sha256": reference["sha256"], "preview": content[:preview_limit],
                         "truncated": len(content) > preview_limit, "total_chars": len(content),
                         "read_tool": "read_team_artifact"},
                source=SourceRef(artifact_id, "team_artifact"), required=True,
                trust_level="external_data", source_version=reference["sha256"],
            ))

    def read(self, artifact_id, offset=0, limit=6000):
        if artifact_id not in self.references:
            raise ValueError("产物不属于当前子任务的直接依赖")
        artifact = self.store.artifact(self.team_id, artifact_id)
        if artifact["sha256"] != self.references[artifact_id]:
            raise ValueError("产物版本不一致")
        content = artifact["content"]
        return {"artifact_id": artifact_id, "sha256": artifact["sha256"],
                "content": content[offset:offset + limit], "total_chars": len(content),
                "next_offset": offset + limit if offset + limit < len(content) else None}

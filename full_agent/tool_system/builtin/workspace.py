"""文件工具共享工作目录约束；这不是操作系统沙箱。"""

from dataclasses import dataclass
from pathlib import Path

from ..errors import ToolFailure


@dataclass(frozen=True)
class Workspace:
    root: Path

    def __post_init__(self) -> None:
        root = Path(self.root).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("工具工作目录必须是已存在的目录")
        object.__setattr__(self, "root", root)

    def resolve(self, path: str) -> Path:
        """允许目录内的相对/绝对路径，拒绝越界、符号链接和常见配置凭据。"""
        if not path.strip() or "\0" in path:
            raise ToolFailure("INVALID_PATH", "路径不能为空或包含空字符")
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        try:
            relative = candidate.relative_to(self.root)
        except ValueError as error:
            raise ToolFailure("PATH_NOT_ALLOWED", "路径必须位于配置的工作目录内") from error
        if ".." in relative.parts:
            raise ToolFailure("PATH_NOT_ALLOWED", "路径不能包含上级目录跳转")
        current = self.root
        for part in relative.parts:
            if part in {".git", ".env", "config.json"} or part.startswith(".env."):
                raise ToolFailure("PATH_NOT_ALLOWED", "文件工具不允许访问版本库元数据或配置凭据")
            current = current / part
            if current.is_symlink():
                raise ToolFailure("PATH_NOT_ALLOWED", "文件工具不允许经过符号链接")
        return current


def clip_text(text: str, max_bytes: int) -> tuple[str, bool]:
    """按 UTF-8 字节限制文本，避免在多字节字符中间截断。"""
    encoded = text.encode("utf-8")
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), len(encoded) > max_bytes

"""工作目录内的 UTF-8 文本读写；写入默认不覆盖，发布采用原子文件操作。"""

import codecs
import os
from pathlib import Path
import stat
import tempfile

from ..errors import ToolFailure
from ..models import ToolSpec
from .workspace import Workspace


READ_SPEC = ToolSpec(
    name="read",
    description=("读取工作目录内的 UTF-8 文本文件，返回 content、truncated 和 next_offset。"
                 "offset 是字节偏移，续读时使用上次的 next_offset；单次最多 8192 字节。"
                 "不支持二进制文件、符号链接、config.json、.env 和 .git。"),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "max_bytes": {"type": "integer", "minimum": 4, "maximum": 8192, "default": 8192},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    idempotent=True,
)

WRITE_SPEC = ToolSpec(
    name="write",
    description=("在工作目录内创建 UTF-8 文本文件，可创建父目录。默认拒绝覆盖；"
                 "覆盖必须显式传 overwrite=true。单次内容最多 32768 字节。"
                 "不支持符号链接、config.json、.env 和 .git；写入可能改变现有数据。"),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "content": {"type": "string", "maxLength": 32768},
            "overwrite": {"type": "boolean", "default": False},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    permission="write",
)


class FileTools:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def read(self, path: str, offset: int = 0, max_bytes: int = 8192) -> dict:
        target = self.workspace.resolve(path)
        try:
            # NONBLOCK 避免误读 FIFO 时阻塞；NOFOLLOW 再次防止最终路径变成符号链接。
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(target, flags), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ToolFailure("NOT_A_FILE", "只能读取普通文本文件")
                stream.seek(offset)
                raw = stream.read(max_bytes + 1)
        except FileNotFoundError as error:
            raise ToolFailure("FILE_NOT_FOUND", "文件不存在") from error
        except IsADirectoryError as error:
            raise ToolFailure("NOT_A_FILE", "目标是目录，不能作为文件读取") from error
        except OSError as error:
            raise ToolFailure("FILE_READ_ERROR", "无法读取文件，请检查路径和系统权限") from error
        truncated = len(raw) > max_bytes
        try:
            # 流式解码器保留末尾未完成字符，下一次从完整字符边界续读。
            decoder = codecs.getincrementaldecoder("utf-8")()
            content = decoder.decode(raw[:max_bytes], final=not truncated)
        except UnicodeError as error:
            raise ToolFailure("INVALID_ENCODING", "文件不是 UTF-8 文本，或 offset 未对齐字符边界") from error
        if "\0" in content:
            raise ToolFailure("INVALID_ENCODING", "文件包含二进制内容")
        return {
            "path": str(target.relative_to(self.workspace.root)),
            "content": content,
            "truncated": truncated,
            "next_offset": offset + len(content.encode("utf-8")),
        }

    def write(self, path: str, content: str, overwrite: bool = False) -> dict:
        target = self.workspace.resolve(path)
        try:
            data = content.encode("utf-8")
        except UnicodeError as error:
            raise ToolFailure("INVALID_ENCODING", "写入内容包含无效的 Unicode 字符") from error
        if len(data) > 32768:
            raise ToolFailure("FILE_TOO_LARGE", "写入内容不能超过 32768 字节")
        temporary: Path | None = None
        existing_mode: int | None = None
        try:
            if target.exists():
                if not target.is_file():
                    raise ToolFailure("NOT_A_FILE", "只能写入普通文本文件")
                if not overwrite:
                    raise ToolFailure("FILE_EXISTS", "文件已存在；如需覆盖，显式设置 overwrite=true")
                existing_mode = stat.S_IMODE(target.stat().st_mode)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".agent-write-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            if existing_mode is not None:
                temporary.chmod(existing_mode)
            if overwrite:
                os.replace(temporary, target)
            else:
                # link 不覆盖目标，即使目标在检查后被另一个调用创建，也会失败。
                os.link(temporary, target)
        except FileExistsError as error:
            raise ToolFailure("FILE_EXISTS", "文件已存在，未覆盖") from error
        except OSError as error:
            raise ToolFailure("FILE_WRITE_ERROR", "无法写入文件，请检查路径和系统权限") from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return {"path": str(target.relative_to(self.workspace.root)), "bytes_written": len(data)}

"""按段落和章节打包；超长块优先在换行/句末切分，最终按真实 token 硬限制。"""

import re
from functools import lru_cache
from typing import Protocol

from .models import Block, Chunk


class TokenCounter(Protocol):
    identity: str

    def count_tokens(self, text: str) -> int: ...


class CharacterCounter:
    """显式无模型模式：以字符作保守预算单位，不声称等于 BGE token。"""
    identity = "unicode-character-v1"

    def count_tokens(self, text: str) -> int:
        return len(text) + 2


class StructuredChunker:
    def __init__(self, counter, target: int = 360, overlap: int = 40):
        self.counter, self.target, self.overlap = counter, target, overlap

    @property
    def identity(self) -> str:
        return f"structure-v1:{self.target}:{self.overlap}:{self.counter.identity}"

    def split(self, title: str, blocks: list[Block]) -> list[Chunk]:
        result = []
        pending, section, locations = "", "", []

        @lru_cache(maxsize=128)
        def prefix(heading):
            # 超长标题也须计入预算；只缩短 embedding 的标题，元数据保存完整章节。
            value = f"{title}\n{heading}\n"
            while self.counter.count_tokens(value) > self.target // 3:
                value = value[:max(1, len(value) // 2)]
            return value

        def emit(content, heading, location):
            if content.strip():
                result.append(Chunk(content, prefix(heading) + content, heading, location, len(result)))

        def flush():
            nonlocal pending, locations
            if pending:
                emit(pending, section, ";".join(dict.fromkeys(locations)))
            pending, locations = "", []

        for block in blocks:
            if pending and (block.section != section or block.kind in {"code", "table"}):
                flush()
            section = block.section
            if self.counter.count_tokens(prefix(section) + block.content) <= self.target:
                joined = pending + "\n\n" + block.content if pending else block.content
                if self.counter.count_tokens(prefix(section) + joined) > self.target:
                    flush()
                pending = pending + "\n\n" + block.content if pending else block.content
                locations.append(block.location)
                if block.kind in {"code", "table"}:
                    flush()
                continue
            flush()
            text, start = block.content, 0
            while start < len(text):
                lo, hi = start + 1, len(text)
                if self.counter.count_tokens(prefix(section) + text[start:lo]) > self.target:
                    raise ValueError("单字符已超过 token 预算")
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if self.counter.count_tokens(prefix(section) + text[start:mid]) <= self.target:
                        lo = mid
                    else:
                        hi = mid - 1
                end = lo
                if end < len(text):
                    boundaries = [m.end() for m in re.finditer(r"[。！？.!?\n]", text[start:end])]
                    if boundaries and boundaries[-1] >= (end - start) // 2:
                        end = start + boundaries[-1]
                emit(text[start:end], section, block.location + f";chars={start}-{end}")
                if end == len(text):
                    break
                next_start = end
                if block.kind == "paragraph":
                    # 只在同一超长段落内重叠；代码/表格分块使用原始行范围定位。
                    while next_start > start + 1 and self.counter.count_tokens(text[next_start - 1:end]) <= self.overlap:
                        next_start -= 1
                start = max(start + 1, next_start)
        flush()
        if any(self.counter.count_tokens(c.embedding_text) > self.target for c in result):
            raise ValueError("切分超过预算")
        return result

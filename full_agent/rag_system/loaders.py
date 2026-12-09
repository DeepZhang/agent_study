"""保留结构与来源；首版支持 UTF-8 MD/TXT 和可提取文字的 PDF。"""

from pathlib import Path
import re

from .errors import RagError
from .models import Block


def load_document(path: Path, max_bytes: int) -> tuple[str, list[Block], bytes]:
    with path.open('rb') as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise RagError("文档超过导入大小限制")
    if path.suffix.lower() == ".pdf":
        from io import BytesIO
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted:
            raise RagError("首版不支持加密 PDF")
        blocks = []
        for page_no, page in enumerate(reader.pages, 1):
            text = page.extract_text() or ""
            for paragraph in re.split(r"\n\s*\n", text):
                if paragraph.strip():
                    blocks.append(Block(paragraph.strip(), "", f"page={page_no}"))
        if not blocks:
            raise RagError("PDF 没有可提取文字，需先进行 OCR")
        return path.stem, blocks, raw
    if path.suffix.lower() not in {".md", ".txt"}:
        raise RagError("首版仅支持 .md、.txt、文字 PDF")
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if "\0" in text:
        raise RagError("文档包含无效空字符")
    lines = text.splitlines()
    blocks, headings, buffer = [], [], []
    start, fence = 1, None

    def flush(end):
        if buffer and any(line.strip() for line in buffer):
            content = "\n".join(buffer).strip("\n")
            kind = "code" if re.match(r"\s*(`{3,}|~{3,})", content) else "table" if content.lstrip().startswith("|") else "paragraph"
            blocks.append(Block(content, " / ".join(headings), f"lines={start}-{end}", kind))
        buffer.clear()

    for number, line in enumerate(lines, 1):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line) if path.suffix.lower() == ".md" else None
        if marker:
            if fence is None:
                flush(number - 1)
                start, fence = number, marker.group(1)
                buffer.append(line)
            else:
                buffer.append(line)
                if marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                    flush(number)
                    fence = None
            continue
        if fence is not None:
            buffer.append(line)
            continue
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line) if path.suffix.lower() == ".md" else None
        if heading:
            flush(number - 1)
            level = len(heading.group(1))
            headings = headings[:level - 1] + [heading.group(2)]
            start = number
            buffer.append(line)
            flush(number)
        elif not line.strip():
            flush(number - 1)
        else:
            if not buffer:
                start = number
            buffer.append(line)
    flush(len(lines))
    if not blocks:
        raise RagError("不能导入空文档")
    return path.stem, blocks, raw

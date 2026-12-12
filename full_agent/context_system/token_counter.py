"""生成模型计数器独立于 BGE；未知模型默认采用有明确标签的保守估算。"""

import json
from typing import Protocol


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class TokenCounter(Protocol):
    identity: str

    def count_request(self, request: dict) -> int: ...


class ConservativeTokenCounter:
    identity = "utf8-bytes-plus-overhead-estimate-v1"

    def count_request(self, request: dict) -> int:
        # 不宣称是模型服务端的精确计数；未知 tokenizer/隐藏格式仍需安全余量。
        return len(json_text(request).encode('utf-8')) + 32


class TiktokenCounter:
    """仅由宿主显式指定编码；消息/工具协议开销仍是估算，不猜自定义模型。"""

    def __init__(self, encoding: str):
        import tiktoken

        self.encoding = tiktoken.get_encoding(encoding)
        self.identity = f"tiktoken:{encoding}:json-plus-overhead-estimate-v1"

    def count_request(self, request: dict) -> int:
        return len(self.encoding.encode(json_text(request), disallowed_special=())) + 32 + 16 * (
            len(request.get('input', [])) + len(request.get('tools', [])))

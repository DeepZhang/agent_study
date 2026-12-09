"""中文分词后写入 FTS5；查询构造为有界的 OR 条件，不接受原始 MATCH 表达式。"""

import re
from functools import lru_cache


@lru_cache(maxsize=1)
def shared_tokenizer():
    import jieba

    tokenizer = jieba.Tokenizer()
    tokenizer.initialize()
    return tokenizer


class ChineseLexicalAnalyzer:
    identity = "jieba-search-v1"

    def __init__(self):
        self.tokenizer = shared_tokenizer()

    def tokens(self, text: str) -> list[str]:
        return list(dict.fromkeys(token.lower() for token in self.tokenizer.cut_for_search(text)
            if token.strip() and re.search(r"[\w\u4e00-\u9fff]", token)))

    def document(self, text: str) -> str:
        # 文档保留词频；BM25 使用实际重复次数。
        return " ".join(token.lower() for token in self.tokenizer.cut_for_search(text)
            if token.strip() and re.search(r"[\w\u4e00-\u9fff]", token))

    def query(self, text: str) -> str:
        return " OR ".join('"' + token.replace('"', '""') + '"' for token in self.tokens(text)[:32])

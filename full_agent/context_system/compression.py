"""可追溯的确定性压缩；摘要保留来源、版本摘要和原文取回键。"""

from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import json
from threading import RLock
from typing import Protocol


class Summarizer(Protocol):
    def summarize(self, item): ...


class CompressionSourceStore(Protocol):
    def save(self, original, summary) -> None: ...

    def load(self, summary_item_id: str): ...


class InMemoryCompressionSourceStore:
    """摘要原文的进程内有界存储；生产环境应由文件/对象存储实现同一协议。"""

    def __init__(self, capacity: int = 32):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("压缩原文存储容量必须为正整数")
        self.capacity = capacity
        self._items = {}
        self._order = []
        self._lock = RLock()

    def save(self, original, summary) -> None:
        value = {
            "summary_item_id": summary.item_id,
            "original": deepcopy(original),
            "original_sha256": original.content_sha256,
        }
        with self._lock:
            self._items[summary.item_id] = value
            if summary.item_id in self._order:
                self._order.remove(summary.item_id)
            self._order.append(summary.item_id)
            while len(self._order) > self.capacity:
                removed = self._order.pop(0)
                self._items.pop(removed, None)

    def load(self, summary_item_id: str):
        with self._lock:
            return deepcopy(self._items[summary_item_id])


@dataclass(frozen=True)
class CompressionEvidence:
    summary_item_id: str
    original_item_id: str
    original_sha256: str
    source_id: str
    original_version: str


class HistorySummarizer:
    """只压缩已经完整返回且非当前活动的工具交互组。"""

    def summarize(self, item):
        if item.required or item.active or not item.compressible or item.kind != 'tool_history':
            return None
        calls, outputs = [], []
        for value in item.content:
            if value.get('type') == 'function_call':
                calls.append({'call_id': value['call_id'], 'name': value['name']})
            elif value.get('type') == 'function_call_output':
                entry = {
                    'call_id': value['call_id'],
                    'output_preview': value['output'][:240],
                    'preview_truncated': len(value['output']) > 240,
                }
                try:
                    data = json.loads(value['output'])
                    if isinstance(data, dict):
                        for key in ('success', 'error_code'):
                            if key in data:
                                entry[key] = data[key]
                        if isinstance(data.get('error'), dict) and isinstance(data['error'].get('code'), str):
                            entry['error_code'] = data['error']['code']
                except (ValueError, TypeError):
                    pass
                outputs.append(entry)
        if not calls:
            return None
        evidence = asdict(CompressionEvidence(
            summary_item_id=item.item_id + ':summary',
            original_item_id=item.item_id,
            original_sha256=item.content_sha256,
            source_id=item.source.source_id,
            original_version=item.source_version or "sha256:" + item.content_sha256,
        ))
        return replace(
            item,
            item_id=item.item_id + ':summary',
            kind='history_summary',
            wire_format='data',
            content={
                'summary_type': 'completed_tool_trace_preview',
                'covered_ids': [item.item_id],
                'evidence': evidence,
                'calls': calls,
                'results': outputs,
                'retrieval_key': item.item_id + ':summary',
                'notice': '有损执行记录预览；不代表已验收事实，完整原文按来源取回。',
            },
            compressible=False,
            trust_level='external_data',
        )

    def compress(self, item):
        """兼容既有调用名。"""
        return self.summarize(item)


HistoryCompressor = HistorySummarizer

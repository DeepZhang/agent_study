"""默认只保留进程内有界快照；资料可能敏感，不自动写磁盘或普通日志。"""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import asdict

from .token_counter import json_text


class InMemorySnapshotStore:
    def __init__(self, capacity=32, max_bytes=8*1024*1024):
        if type(capacity) is not int or capacity < 1 or type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("快照数量和字节上限必须为正整数")
        self.capacity, self.max_bytes = capacity,max_bytes
        self._items = OrderedDict()
        self._bytes = 0

    def save(self, snapshot):
        size = len(json_text(asdict(snapshot)).encode('utf-8'))
        if size > self.max_bytes:
            raise ValueError("单份上下文快照超过存储限制")
        existing = self._items.pop(snapshot.snapshot_id,None)
        if existing:
            self._bytes -= existing[1]
        while self._items and (len(self._items) >= self.capacity or self._bytes+size > self.max_bytes):
            _,(_,removed) = self._items.popitem(last=False)
            self._bytes -= removed
        self._items[snapshot.snapshot_id] = (deepcopy(snapshot),size)
        self._bytes += size

    def load(self, snapshot_id):
        return deepcopy(self._items[snapshot_id][0])

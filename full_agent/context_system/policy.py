"""可配置的预警、近期窗口和按阶段分配的软预算；必需项不参与淘汰。"""

from dataclasses import dataclass, field
import math


@dataclass(frozen=True)
class ContextPolicy:
    compact_at: float = 0.8
    recent_tool_groups: int = 1
    min_relevance: float = 0.05
    max_items: int = 1000
    phase_shares: dict[str, dict[str, float]] = field(default_factory=lambda: {
        'build':{'history':0.5,'rag':0.3,'memory':0.2},
        'fix':{'history':0.7,'rag':0.2,'memory':0.1},
        'plan':{'history':0.3,'rag':0.4,'memory':0.3},
        'replan':{'history':0.3,'rag':0.4,'memory':0.3},
        'verify':{'history':0.7,'rag':0.2,'memory':0.1}})

    def __post_init__(self):
        for value in (self.compact_at,self.min_relevance):
            if type(value) not in (int,float) or not math.isfinite(value):
                raise ValueError("上下文阈值须为有限数字")
        if not 0 < self.compact_at <= 1 or not 0 <= self.min_relevance <= 1:
            raise ValueError("上下文阈值超出范围")
        if type(self.recent_tool_groups) is not int or self.recent_tool_groups < 1:
            raise ValueError("至少保留最近一组工具交互")
        if type(self.max_items) is not int or self.max_items < 1:
            raise ValueError("候选项数量必须为正整数")
        if not isinstance(self.phase_shares,dict) or set(self.phase_shares) != {'plan','build','fix','replan','verify'}:
            raise ValueError("软配额必须为五个阶段指定配置")
        for shares in self.phase_shares.values():
            if (not isinstance(shares,dict) or set(shares) != {'history','rag','memory'}
                    or any(type(v) not in (int,float) or not math.isfinite(v) or v < 0 for v in shares.values())
                    or not math.isclose(sum(shares.values()),1.0)):
                raise ValueError("各阶段软配额须为非负有限数且总和为 1")

    def shares(self, phase):
        return dict(self.phase_shares[phase])


def category(item):
    return item.kind if item.kind in ('memory','rag') else 'history'

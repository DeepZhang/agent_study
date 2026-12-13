"""整组选择：先校验必需项预算，软配额首轮选择后把空余额交给其他类别。"""

from collections import defaultdict
from copy import deepcopy
import math

from .builder import build_payload, validate_native
from .compression import HistoryCompressor, InMemoryCompressionSourceStore
from .errors import ContextError, ContextOverflow
from .policy import category
from .token_counter import json_text


class ContextSelector:
    def __init__(self, counter, policy, compression_sources=None, summarizer=None):
        self.counter, self.policy = counter,policy
        self.compressor = summarizer or HistoryCompressor()
        if not hasattr(self.compressor, "summarize") and not hasattr(self.compressor, "compress"):
            raise ValueError("上下文摘要器必须实现 summarize 或 compress")
        self.compression_sources = compression_sources or InMemoryCompressionSourceStore()

    def select(self, request):
        items = deepcopy(request.items)
        if len(items) > self.policy.max_items:
            raise ContextError("上下文候选数量超过限制")
        ids = [i.item_id for i in items]
        if any(not isinstance(i,str) or not i or i.endswith(':summary') for i in ids) or len(set(ids)) != len(ids):
            raise ContextError("上下文 item_id 必须非空且唯一")
        for item in items:
            if (type(item.priority) is not int or type(item.relevance) not in (int,float)
                    or not math.isfinite(item.relevance) or not 0 <= item.relevance <= 1):
                raise ContextError("上下文优先级或相关性无效")
            if item.trust_level not in ('trusted_contract','external_data'):
                raise ContextError("未知资料信任级别")
            if item.kind in ('task','user_request','constraint','step','verification') and not item.required:
                raise ContextError("任务、用户有效要求、步骤与验收信息必须设为必需项")
            if item.kind in ('rag','memory','tool_history','history_summary') and item.trust_level != 'external_data':
                raise ContextError("记忆、检索和工具资料不能提升为可信契约")
            if item.compressible and (item.wire_format != 'native' or item.kind != 'tool_history'):
                raise ContextError("基础压缩器只接受原生的已完成工具历史")
            if item.active and not item.required:
                raise ContextError("活动交互必须设为必需项")
        # 先验证所有原生交互，不能通过预算淘汰隐藏无效 call_id。
        validate_native(items)
        original = self.counter.count_request(build_payload(request,items))
        excluded, summaries = {}, {}
        groups = defaultdict(list)
        for item in items:
            groups[item.group_id or item.item_id].append(item)
        units = list(groups.values())
        units.sort(key=lambda unit:ids.index(unit[0].item_id))
        candidates, seen = [],set()
        # 必需项首先建立去重标记，防止相同可选项抢占必需项的顺序位置。
        for unit in units:
            if any(i.required for i in unit):
                if any(not i.valid or i.superseded_by for i in unit):
                    raise ContextError("必需项失效或已被替代，调用方须先更新任务状态")
                for i in unit:
                    seen.add((i.kind,i.wire_format,i.trust_level,json_text(i.content)))
        for unit in units:
            required = any(i.required for i in unit)
            reason = None
            if not required:
                if any(not i.valid or i.superseded_by for i in unit):
                    reason = 'invalid_or_superseded'
                elif max(i.relevance for i in unit) < self.policy.min_relevance:
                    reason = 'low_relevance'
                elif all((i.kind,i.wire_format,i.trust_level,json_text(i.content)) in seen for i in unit):
                    reason = 'duplicate'
            if reason:
                excluded.update({i.item_id:reason for i in unit})
            else:
                candidates.append(unit)
                seen.update((i.kind,i.wire_format,i.trust_level,json_text(i.content)) for i in unit)
        positions = {i.item_id:n for n,i in enumerate(items)}
        replacements = {}

        def flatten(units):
            return sorted([i for unit in units for i in unit],key=lambda i:positions.get(i.item_id,
                positions.get(i.item_id.removesuffix(':summary'),len(items))))

        def count(units):
            return self.counter.count_request(build_payload(request,flatten(units)))

        required = [u for u in candidates if any(i.required for i in u)]
        required_tokens = count(required)
        if required_tokens > request.budget.input_limit:
            raise ContextOverflow(required_tokens,request.budget.input_limit)
        # 预警只触发旧历史压缩；不强制填满窗口，也不压缩当前/必需组。
        if count(candidates) > request.budget.input_limit * self.policy.compact_at:
            for number,unit in enumerate(candidates):
                if any(i.required or i.active for i in unit):
                    continue
                operation = getattr(self.compressor, "summarize", None) or self.compressor.compress
                compressed = [operation(i) for i in unit]
                if all(compressed) and count([compressed]) < count([unit]):
                    for old,new in zip(unit,compressed):
                        self.compression_sources.save(old,new)
                    candidates[number] = compressed
                    for old,new in zip(unit,compressed):
                        positions[new.item_id] = positions[old.item_id]
                        replacements[new.item_id] = old.item_id
        optional = [u for u in candidates if not any(i.required for i in u)]
        optional.sort(key=lambda u:(min(i.priority for i in u),-max(i.relevance for i in u),
                                    -max(positions[i.item_id] for i in u)))
        selected = list(required)
        remaining = max(0,request.budget.input_limit-required_tokens)
        usage = defaultdict(int)
        deferred = []
        shares = self.policy.shares(request.phase)
        empty_count = count([])
        for unit in optional:
            cost = max(0,count([unit])-empty_count)
            cat = category(unit[0])
            if usage[cat]+cost <= remaining*shares[cat] and count(selected+[unit]) <= request.budget.input_limit:
                selected.append(unit)
                usage[cat] += cost
            else:
                deferred.append(unit)
        # 预算可相互借用；每次都对完整请求重新计数，不能只把独立片段估算相加。
        for unit in deferred:
            if count(selected+[unit]) <= request.budget.input_limit:
                selected.append(unit)
            else:
                excluded.update({replacements.get(i.item_id,i.item_id):'budget' for i in unit})
        final = flatten(selected)
        for item in final:
            if item.item_id in replacements:
                original_id = replacements[item.item_id]
                summaries[item.item_id] = [original_id]
                excluded[original_id] = 'compressed'
        return final,excluded,summaries,original

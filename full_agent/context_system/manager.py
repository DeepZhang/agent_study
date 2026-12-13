"""统一上下文门面：筛选、组装、复核与快照；不触发检索或摘要模型。"""

from copy import deepcopy
from uuid import uuid4

from .builder import build_payload, validate_native
from .errors import ContextError, ContextOverflow
from .models import ContextSnapshot
from .selection import ContextSelector
from .calibration import UsageCalibrator


class ContextManager:
    def __init__(self, counter, policy, snapshots, *, compression_sources=None,
                 summarizer=None, calibrator=None):
        self.counter, self.policy, self.snapshots = counter,policy,snapshots
        self.selector = ContextSelector(counter,policy,compression_sources,summarizer)
        self.calibrator = calibrator or UsageCalibrator()

    def build(self, request):
        request = deepcopy(request)
        if not request.run_id or not isinstance(request.instructions,str) or not request.instructions.strip():
            raise ContextError("上下文必须具有 run_id 和可信 instructions")
        if request.phase not in ('plan','build','fix','replan','verify'):
            raise ContextError("未知上下文阶段")
        if any(not isinstance(t,dict) or t.get('type') != 'function' or not t.get('name') for t in request.tools):
            raise ContextError("当前仅接受 Responses 函数工具定义")
        original_margin = request.budget.safety_margin
        request.budget = self.calibrator.adjust_budget(request.budget)
        names = [t['name'] for t in request.tools]
        if len(set(names)) != len(names):
            raise ContextError("工具定义重复")
        selected,excluded,summaries,original = self.selector.select(request)
        validate_native(selected)
        payload = build_payload(request,selected)
        total = self.counter.count_request(payload)
        if total > request.budget.input_limit:
            raise ContextOverflow(total,request.budget.input_limit)
        # 对全请求以外的分类统计只作诊断，协议开销与编码边界可能导致不具可加性。
        categories = {}
        for kind in dict.fromkeys(i.kind for i in selected):
            part = build_payload(request,[i for i in selected if i.kind == kind])
            categories[kind] = self.counter.count_request(part)-self.counter.count_request(build_payload(request,[]))
        categories['instructions_tools_overhead'] = self.counter.count_request(build_payload(request,[]))
        recovery_checks = []
        if summaries:
            recovery_checks.append('old_history_compressed_once')
        if any(reason == 'budget' for reason in excluded.values()):
            recovery_checks.append('optional_items_trimmed')
        if request.budget.safety_margin != original_margin:
            recovery_checks.append('usage_calibrated_margin')
        snapshot = ContextSnapshot(str(uuid4()),request.run_id,payload,total,
            [i.item_id for i in selected],excluded,[v[0] for v in summaries.values()],request.phase,
            original,self.counter.identity,categories,summaries,
            ['budget_passed','native_groups_complete','external_data_not_system_role',
             *recovery_checks])
        self.snapshots.save(snapshot)
        return deepcopy(snapshot)

    def inspect(self, snapshot_id):
        return self.snapshots.load(snapshot_id)

    def resolve_compressed(self, summary_item_id: str):
        return self.selector.compression_sources.load(summary_item_id)

    def observe_usage(self, snapshot_id: str, usage: dict) -> None:
        snapshot = self.snapshots.load(snapshot_id)
        ratio = self.calibrator.observe(snapshot.estimated_input_tokens, usage)
        if ratio is None:
            return
        snapshot.actual_input_tokens = usage["input_tokens"]
        snapshot.usage_error_ratio = ratio - 1.0
        if "usage_observed" not in snapshot.checks:
            snapshot.checks.append("usage_observed")
        self.snapshots.save(snapshot)

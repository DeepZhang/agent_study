"""可信入口显式适配；记忆/RAG 只提供资料，任务要求使用独立必需项。"""

from dataclasses import asdict

from ..core.models import SourceRef
from .errors import ContextError
from .models import ContextItem


def native_item(item_id, messages, *, required=True, kind='task', active=False, compressible=False):
    return ContextItem(item_id,kind,messages,SourceRef(item_id,'runtime'),required=required,
        group_id=item_id,trust_level='trusted_contract' if kind == 'task' else 'external_data',
        wire_format='native',active=active,compressible=compressible)


def history_items(history, recent_groups=1):
    """首项任务契约保留原格式；后续模型输出直到所有工具结果到齐为一个单元。"""
    if not history:
        raise ContextError("步骤历史缺少任务契约")
    items = [native_item('task',history[:1])]
    group, pending = [],set()
    for message in history[1:]:
        group.append(message)
        if message.get('type') == 'function_call':
            call_id = message.get('call_id')
            if call_id in pending:
                raise ContextError("同一轮工具调用 ID 重复")
            pending.add(call_id)
        # 以结果结尾意味着本轮 output 已经全部出现；多调用等全部结果到齐。
        elif message.get('type') == 'function_call_output':
            if message.get('call_id') not in pending:
                raise ContextError("工具结果没有对应调用")
            pending.remove(message['call_id'])
            if not pending:
                entry = native_item(f'tool-group-{len(items)}',group,required=False,
                    kind='tool_history',compressible=True)
                entry.source = SourceRef(next(v['call_id'] for v in group if v.get('type') == 'function_call'),
                    'tool_call','runtime executed_calls / raw model_request history')
                items.append(entry)
                group = []
    if pending:
        raise ContextError("存在尚未返回结果的工具调用，不可请求下一轮模型")
    if group:
        # 未分类的原生尾部不能默默丢弃。
        items.append(native_item(f'tail-{len(items)}',group,kind='history',active=True))
    tools = [i for i in items if i.kind == 'tool_history']
    for item in tools[-recent_groups:]:
        item.required, item.active, item.compressible = True,True,False
    return items


def evidence_items(evidence):
    return [ContextItem('rag:'+e.chunk_id,'rag',asdict(e),e.source,relevance=1/(rank+1),
        trust_level='external_data',source_version=e.version_id) for rank,e in enumerate(evidence)]


def memory_items(records):
    return [ContextItem('memory:'+r.memory_id+':'+str(r.version_id),'memory',asdict(r),r.source,
        relevance=1/(rank+1),valid=r.active,trust_level='external_data',
        source_version=r.version_id) for rank,r in enumerate(records)]

"""唯一请求组装器：资料不提升角色；原生工具交互逐组检查 call_id 和顺序。"""

from .errors import ContextError
from .token_counter import json_text


def validate_native(items):
    seen_calls, seen_outputs = set(), set()
    for item in items:
        if item.wire_format != 'native':
            continue
        if not isinstance(item.content,list) or not item.content:
            raise ContextError("原生上下文必须为非空 Responses 项列表")
        pending = set()
        for value in item.content:
            if not isinstance(value,dict):
                raise ContextError("原生 Responses 项必须为对象")
            kind = value.get('type')
            if value.get('role') in ('system','developer'):
                raise ContextError("上下文资料不能声明系统或开发者角色")
            if kind == 'function_call':
                call_id = value.get('call_id')
                if (not isinstance(call_id,str) or not call_id or call_id in seen_calls
                        or not isinstance(value.get('name'),str) or not value['name']
                        or not isinstance(value.get('arguments'),str)):
                    raise ContextError("工具调用标识、名称或参数无效")
                seen_calls.add(call_id)
                pending.add(call_id)
            elif kind == 'function_call_output':
                call_id = value.get('call_id')
                if call_id not in pending or call_id in seen_outputs or not isinstance(value.get('output'),str):
                    raise ContextError("工具结果缺少调用、重复或顺序不匹配")
                pending.remove(call_id)
                seen_outputs.add(call_id)
            elif kind == 'reasoning':
                pass  # 不解码、不截断、不重写 opaque 原生项
            elif kind in (None,'message') and value.get('role') in ('user','assistant'):
                pass
            else:
                raise ContextError("暂不支持该原生 Responses 项类型")
        if pending:
            raise ContextError("工具调用及结果必须位于同一个完整交互项")


def build_payload(request, items):
    inputs = []
    for item in items:
        if item.wire_format == 'native':
            inputs.extend(item.content)
        elif item.wire_format == 'data':
            inputs.append({'role':'user','content':json_text({
                'context_kind':item.kind,'trust_level':item.trust_level,
                'source':{'source_id':item.source.source_id,'kind':item.source.kind,'location':item.source.location},
                'content':item.content})})
        else:
            raise ContextError("未知上下文传输格式")
    payload = {'instructions':request.instructions,'input':inputs,'max_output_tokens':request.budget.output_reserve}
    if request.model:
        payload['model'] = request.model
    if request.tools:
        payload['tools'] = request.tools
    return payload

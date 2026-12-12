"""确定性压缩已完成工具交互；只保留可核对的字段与有标签的原文预览。"""

from dataclasses import replace
import json


class HistoryCompressor:
    def compress(self, item):
        if item.required or item.active or not item.compressible or item.kind != 'tool_history':
            return None
        calls, outputs = [], []
        for value in item.content:
            if value.get('type') == 'function_call':
                calls.append({'call_id':value['call_id'],'name':value['name']})
            elif value.get('type') == 'function_call_output':
                entry = {'call_id':value['call_id'],'output_preview':value['output'][:240],
                         'preview_truncated':len(value['output']) > 240}
                try:
                    data = json.loads(value['output'])
                    if isinstance(data,dict):
                        for key in ('success','error_code'):
                            if key in data:
                                entry[key] = data[key]
                        if isinstance(data.get('error'),dict) and isinstance(data['error'].get('code'),str):
                            entry['error_code'] = data['error']['code']
                except (ValueError,TypeError):
                    pass
                outputs.append(entry)
        if not calls:
            return None
        return replace(item,item_id=item.item_id+':summary',kind='history_summary',wire_format='data',
            content={'summary_type':'completed_tool_trace_preview','covered_ids':[item.item_id],
                     'calls':calls,'results':outputs,'notice':'有损执行记录预览；不代表已验收事实，完整原文按来源读取。'},
            compressible=False,trust_level='external_data')

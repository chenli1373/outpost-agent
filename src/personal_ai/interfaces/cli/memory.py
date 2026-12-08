import argparse
from datetime import datetime, timezone
from pathlib import Path
import shlex
from urllib.parse import urlencode


class MemoryParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def memory_query(arguments, *, task_id=None, project_key=None):
    parser = MemoryParser(prog='/memory', add_help=False)
    parser.add_argument('query', nargs='*')
    parser.add_argument('--kind', choices=('user', 'feedback', 'project', 'reference'))
    parser.add_argument('--status', choices=('candidate', 'confirmed', 'disabled', 'deleted'))
    parser.add_argument('--scope')
    options = parser.parse_args(shlex.split(arguments))
    params = {'q': ' '.join(options.query)}
    for name in ('kind', 'status'):
        if value := getattr(options, name):
            params[name] = value
    if options.scope is not None:
        params['scope'] = ('global' if options.scope == 'global' else
                           str(Path(options.scope).expanduser().resolve()))
    elif task_id is not None:
        params['task_id'] = task_id
    else:
        params['current_scope'] = 'true'
        if project_key:
            params['project_key'] = project_key
    return '/memories?' + urlencode(params)


def format_memories(data):
    counts = data['status']['by_status']
    lines = [f"记忆范围：{data['scope']}",
             f"命中 {len(data['items'])} 条 / 范围内共 {data['status']['total']} 条；"
             f"候选 {counts['candidate']}，已确认 {counts['confirmed']}，停用 {counts['disabled']}，已逻辑删除 {counts['deleted']}。"]
    if 'task_memory_ids' in data:
        ids = '、'.join(f'#{number}' for number in data['task_memory_ids']) or '无'
        lines.append(f'当前任务冻结的记忆编号：{ids}。管理查询结果不代表当前任务已使用。')
    if diagnostics := data.get('diagnostics'):
        eligible = '、'.join(f'#{number}' for number in diagnostics['currently_eligible_ids']) or '无'
        memory_tokens = diagnostics.get('memory_tokens')
        memory_status = diagnostics.get('memory_token_status', 'unknown')
        memory_text = ('未知（unknown）' if memory_tokens is None
                       else f'{memory_tokens}（{memory_status}）')
        lines.append(f'当前仍符合使用条件：{eligible}。记忆专属 Token：{memory_text}。')
        used, limit = diagnostics['context_chars_used'], diagnostics['context_chars_limit']
        if used is not None and limit is not None:
            lines.append(f'Runtime 上下文记录：{used}/{limit} 字符。')
        for item in diagnostics['filtered']:
            lines.append(f"  未纳入当前可用项 #{item['id']}：{item['reason']}")
        lines.append(diagnostics['note'])
    now = datetime.now(timezone.utc).timestamp()
    for row in data['items']:
        expired = row['expires_at'] is not None and row['expires_at'] <= now
        state = {'candidate': '候选', 'confirmed': '已确认', 'disabled': '停用', 'deleted': '已逻辑删除'}[row['status']]
        source = {'user': '用户记录', 'ticket': f"工单 #{row['source_ticket']}",
                  'observation': f"观察批次 #{row['source_batch']}"}[row['source']]
        lines.append(f"\n#{row['id']} · {row['category']} · {state}{' · 已过期' if expired else ''}")
        lines.append(f"  {row['key']}：{row['value']}")
        lines.append(f'  来源：{source}')
        if row['expires_at'] is not None:
            lines.append('  有效至：' + datetime.fromtimestamp(row['expires_at'], timezone.utc).isoformat())
        if row['replaced_id'] is not None:
            lines.append(f"  替代记忆：#{row['replaced_id']}")
        if row['match_terms']:
            lines.append('  命中词：' + '、'.join(row['match_terms']))
    if not data['items']:
        lines.append('没有匹配记忆。')
    return '\n'.join(lines)

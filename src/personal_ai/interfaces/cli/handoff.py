"""总会话交接入口。只匹配完整的管理请求。"""
import re
from urllib.parse import urlencode


def handoff_intent(prompt):
    text = re.sub(r'^(?:请|麻烦|帮我|我们|那就)+', '', prompt.strip().rstrip('。！!'))
    if text in ('/handoff', '查看交接记录', '查看工作记录', '看看交接记录', '查看交接详情', '上次讨论到哪了', '上次讨论到哪了？'):
        return 'show', {}
    if text in ('导出交接文档', '导出工作记录', '导出交接记录'):
        return 'export', {}
    if text in ('清除交接记录', '断开交接', '停止接续之前的工作'):
        return 'clear', {}
    if re.fullmatch(r'(?:这个会话聊得太久了，?)?(?:换|开|切到|新开|新建)(?:一?个)?新?(?:总)?(?:会话|对话)[，, ]*(?:继续|接着|接续|接着聊|接着做)(?:当前工作|之前的工作|聊|做)?|/new continue', text):
        return 'current', {}
    if re.fullmatch(r'(?:继续|接续|接着|恢复)(?:上一个|上个|上一|上次)(?:总)?(?:会话|对话)(?:的工作|的内容|的任务)?', text):
        return 'previous', {}
    if text in ('接续其他历史工作', '继续之前的工作', '继续上次的工作', '接续历史工作', '继续以前的工作'):
        return 'choose', {}
    if match := re.fullmatch(r'(昨天|今天|前天)(?:那个|那件|的)?(?:还没做完的事(?:情)?|工作|会话)[，, ]*(?:我们)?(?:继续|接着弄|接着做)', text):
        return 'choose', {'query': match[1]}
    if match := re.fullmatch(r'(?:接续|继续)(?:之前的|上次的)?(.{1,60}?)(?:的会话|的工作)', text):
        return 'choose', {'query': match[1]}
    if match := re.fullmatch(r'(查看原文|移除工作记录|删除交接记录|更正工作记录|更正交接记录)\s*#?(\d{1,18})(?:[：: ]+(.+))?', text):
        kind = 'correct' if match[1].startswith('更正') else 'original' if match[1] == '查看原文' else 'remove'
        if (kind == 'correct') == bool(match[3]):
            return kind, {'number': int(match[2]), 'text': match[3] or ''}
    if match := re.fullmatch(r'(?:查找交接记录|查找工作记录)[：: ]+(.+)', text):
        return 'show', {'text': match[1]}


def handle_handoff(api, intent, *, display, choose, confirm):
    action, params = intent
    if action in ('current', 'previous', 'choose'):
        options = api('/daily-chat/work-options?' + urlencode(params))
        others = options['others']
        if action == 'current' and not options['current']:
            display('当前总会话还没有新消息。可以直接继续，或说“继续上一个会话的工作”。')
            return
        if action == 'current':
            selected = options['current']
        elif others:
            index = 0
            if action == 'choose' and len(others) > 1:
                index = choose('想继续哪项工作？', [f"{row['updated_at'][:10]} · #{row['id']} · {row['title']}" for row in others])
                if index is None:
                    return
            selected = others[index]
        else:
            display('没有找到可接续的总会话。可以说“接续历史工作”查看其他会话。')
            return
        action, params = 'continue', {'source': selected['id'], 'last': selected['last']}
    if action in ('remove', 'clear') and not confirm('仅移除此会话的交接引用，保留原聊天。输入“确认”继续，回车取消 › '):
        return
    result = api('/daily-chat/work', method='POST', body={'action': action, **params})
    if action == 'original':
        display(result['original'])
    elif action == 'export':
        display('交接文档已保存到 ' + result['path'])
    elif action in ('correct', 'remove', 'clear'):
        display('交接记录已更新。原聊天保持不变。')
    elif action == 'continue':
        display(f"已在新会话接续总会话 #{selected['id']}")
        items = result['items']
        recent = [item for item in items if item['kind'] in ('用户变更', '用户更正', '目标与进度', '任务状态')]
        if items and (not recent or items[-1] != recent[-1]):
            recent.append(items[-1])
        for entry in recent[-3:]:
            display(f"  {entry['kind']} · {' '.join(entry['text'].split())[:120]}")
        display('可以直接继续，或说“查看交接记录”。旧授权不会转移。')
        return True
    elif not result['items'] and params.get('text'):
        display('没找到匹配的工作记录，可以换一个关键词。')
    elif not result['items']:
        display('这里还没有工作记录。可以说“继续上一个会话的工作”。')
    else:
        for entry in result['items']:
            display(f"#{entry['id']} · {entry['kind']} · 来自会话 {entry['session']}\n  {entry['text']}")
        number = result['items'][-1]['id']
        display(f'可说“查看原文 {number}”“更正工作记录 {number} 改为周五”或“导出交接文档”。')

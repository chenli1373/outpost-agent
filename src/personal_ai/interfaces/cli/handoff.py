"""总会话交接入口。只匹配完整的管理请求。"""
import re
from urllib.parse import urlencode

from ...domain.work_dialogue import parse_turn


_ITEM_ACTIONS = {'新工作': 'start', '新建工作': 'start', '新建工作事项': 'start', '开始一项新工作': 'start',
                 '重新打开': 'focus', '切回': 'focus', '恢复工作': 'focus', '继续工作事项': 'focus',
                 '查看归档': 'inspect_item', '查看事项': 'inspect_item', '回顾工作': 'inspect_item',
                 '搁置工作': 'hold', '归档工作': 'finish', '取消工作事项': 'cancel_item'}


def _item_intent(text):
    if re.fullmatch(r'(?:查看|看看|显示|回顾)?(?:当前|这项)?工作(?:的)?(?:摘要|进展|进度|小结)|(?:现在|我们|这项工作)?(?:做到哪了|进展到哪了|还有什么没做完)[？?]?', text):
        return 'summary', {}
    if match := re.fullmatch(r'(引用|取消引用)(?:工作)?记录\s*#?(\d{1,18})', text):
        return ('reference' if match[1] == '引用' else 'unreference'), {'number': int(match[2])}
    if text in ('查看工作清单', '查看当前工作', '还有哪些工作没做完', '看看未完成的工作', '还有哪些工作没完成', '工作清单'):
        return 'overview', {}
    if text in ('查看归档', '查看工作档案', '我最近完成了哪些事情', '最近完成了哪些工作', '查看已完成的工作'):
        return 'archives', {}
    if text in ('撤销归档', '刚才那个任务还没做完', '刚才那个还没做完'):
        return 'undo_finish', {}
    if re.fullmatch(r'(?:这项工作|这个任务|这件事|这个|当前工作)(?:已经)?(?:做完了|完成了|可以归档了|归档吧)|归档当前工作|验收通过，归档', text):
        return 'finish', {}
    if text in ('取消这项工作', '这件事不做了', '这个任务不需要了', '这个工作取消了'):
        return 'cancel_item', {}
    if match := re.fullmatch(r'(?:这个任务|这项工作|这个|这件事)?(?:先放一放|先放一下|先搁置|暂时搁置|先放一边|等我验收|等待验收|等待确认|等待条件)(?:[，,：:](.{1,160}))?', text):
        if match[1] and re.search('帮我|切回|回到|继续|另外|请|看看|能不能|[？?]', match[1]):
            return None
        head = re.split('[，,：:]', text)[0]
        action = 'review' if '验收' in head else 'wait' if '等待' in head else 'hold'
        return action, {'text': '\n' + (match[1] or '')}
    for prefix in sorted(_ITEM_ACTIONS, key=len, reverse=True):
        if text.startswith(prefix):
            title = text[len(prefix):].lstrip(' ：:')
            if re.fullmatch(r'[^，,。！？?：:\n]{1,64}', title):
                if _ITEM_ACTIONS[prefix] != 'start' and re.fullmatch(r'#\d{1,18}', title):
                    return _ITEM_ACTIONS[prefix], {'number': int(title[1:])}
                return _ITEM_ACTIONS[prefix], {'text': title}


def _display_works(display, works):
    for item in works:
        note = ' · ' + item['note'] if item['note'] else ''
        display(f"  #{item['number']} · {item['state']} · {item['title']}{note}")


def handoff_intent(prompt):
    text = re.sub(r'^(?:请|麻烦|帮我|我们|那就)+', '', prompt.strip().rstrip('。！!'))
    if turn := parse_turn(prompt.strip()):
        if turn.has_request and turn.mode != 'known':
            return None
        if not turn.has_request and (turn.previous or turn.target or turn.reason or text.endswith(('先这样吧', '先到这里', '先不做了'))):
            return 'transition', {'text': prompt.strip()}
    if item := _item_intent(text.rstrip('？?') if '哪些' in text else text):
        return item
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
    if action in ('continue', 'show', 'inspect_item'):
        _display_works(display, result.get('works', []))
    if action == 'summary':
        if not result['works']:
            display('还没有选定当前工作。说“查看工作清单”可以找到之前的事项。')
            return
        _display_works(display, result['works'])
        if not result['summary']:
            display('暂时没有提取到明确的目标或进度。可以说“查看工作记录”回顾原话。')
            return
        for fact in result['summary']:
            display(f"  {fact['section']} · {fact['text']}  #{fact['id']}")
        number = result['summary'][-1]['id']
        display(f'可说“查看原文 {number}”或“更正工作记录 {number} …”。')
    elif action == 'transition':
        _display_works(display, result['works'])
        display('可以直接继续。' if result['works'][-1]['state'] == '当前' else '已记下。后台任务不受影响。')
    elif action in ('reference', 'unreference'):
        display('已引用到当前工作。' if action == 'reference' else '已取消引用。')
    elif action in ('overview', 'archives', 'undo_finish', 'wait', 'review', *_ITEM_ACTIONS.values()) and action != 'inspect_item':
        _display_works(display, result['works'])
        if action == 'archives':
            display('可说“查看归档 #编号”回顾，或“重新打开 #编号”继续。' if result['works'] else '还没有归档工作。')
        elif action == 'overview':
            display('可以说“切回工作名”或“新工作：春游安排”。' if result['works'] else '暂无未完成事项。可以说“新工作：春游安排”。')
        elif action in ('finish', 'cancel_item'):
            display('已归档。说“撤销归档”可恢复。后台任务不受影响。')
        elif action in ('hold', 'wait', 'review'):
            display('已记下。后台任务不受影响。可以说“切回工作名”。')
        else:
            display('可以直接继续。说“这个做完了”可归档。')
    elif action == 'inspect_item' and result['items']:
        for entry in result['items']:
            display(f"记录 #{entry['id']} · {entry['kind']}\n  {entry['text']}")
        example = result['items'][0]['id']
        display(f'仅供回顾。可说“引用记录 {example}”把该条资料带入当前工作，或“重新打开工作名”继续。')
    elif action == 'inspect_item':
        display('这项工作还没有可回顾的记录。')
    elif action == 'original':
        display(result['original'])
    elif action == 'export':
        display('交接文档已保存到 ' + result['path'])
    elif action in ('correct', 'remove', 'clear'):
        display('交接记录已更新。原聊天保持不变。')
    elif action == 'continue':
        display(f"已在新会话接续总会话 #{selected['id']}")
        items = result['items']
        if summary := result.get('summary'):
            latest = {fact['section']: fact for fact in summary}
            labels = ('目标', '未解决', '下一步') if latest.keys() & {'目标', '未解决', '下一步'} else tuple(latest)[-2:]
            for label in labels:
                if label in latest:
                    display(f"  {label} · {latest[label]['text']}")
            display('可以直接继续，或说“查看工作摘要”核对进度和要求。旧授权不会转移。')
            return True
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

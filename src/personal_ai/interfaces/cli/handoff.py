"""总会话交接入口。只匹配完整的管理请求。"""
import re
from urllib.parse import urlencode

from ...domain.work_dialogue import parse_turn


_ITEM_ACTIONS = {'新工作': 'start', '新建工作': 'start', '新建工作事项': 'start', '开始一项新工作': 'start',
                 '重新打开': 'focus', '切回': 'focus', '恢复工作': 'focus', '继续工作事项': 'focus',
                 '查看归档': 'inspect_item', '查看事项': 'inspect_item', '回顾工作': 'inspect_item',
                 '搁置工作': 'hold', '归档工作': 'finish', '取消工作事项': 'cancel_item'}


def _item_intent(text):
    if re.fullmatch(r'(?:这个|这件事|这项工作|这个任务)?(?:先放一下|先放一放|先搁置|先放一边)[，,。 ]*(?:我)?(?:还有|有|想说)(?:另)?一?件?(?:个)?(?:别的)?事(?:情)?', text):
        return 'hold', {}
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
    for action, expressions in {
        'dream_on': ('开启空闲整理', '打开自动整理', '空闲时帮我整理工作摘要', '开启自动整理工作摘要', '有空就帮我整理工作进度'),
        'dream_off': ('关闭空闲整理', '关闭自动整理', '不要自动整理工作摘要', '停止自动整理工作摘要'),
        'dream_status': ('查看空闲整理', '查看整理状态', '工作摘要整理好了吗', '查看自动整理状态'),
        'dream_retry': ('现在整理工作摘要', '整理一下工作摘要', '重新整理工作摘要', '现在整理一下工作进度'),
        'dream_undo': ('撤销上次整理', '撤销上次工作摘要', '回退工作摘要'),
    }.items():
        if text.rstrip('？?') in expressions:
            return action, {}
    if re.fullmatch(r'(?:这个|这项工作|这件事|这个任务)(?:已经|也)?(?:差不多了|基本完成了|基本做完了|应该可以了)', text):
        return 'check_finish', {}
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


def _dream_control(api, action, display, confirm):
    def request(name, **fields):
        return api('/daily-chat/dreaming', method='POST', body={'action': name, **fields})

    if action == 'dream_on':
        state = request('dream_status')
        display(f"空闲 5 分钟后，{state['model']} 会分项整理本会话及接续会话中的工作对话，包括已有记录和归档工作。")
        display('只发送工作文字，不附带图片、文件或工具权限。每批占用一次共享自动额度，关闭时清除本会话的模型摘要。')
        if not confirm('输入“确认”开启，回车取消 › '):
            return
        state = request(action, confirmation=state['confirmation'])
    else:
        state = request(action)
    if not state['enabled']:
        display('空闲整理已关闭，仍可查看本地工作摘要。说“开启空闲整理”可以启用。')
        return
    if not state['matches']:
        display('模型已切换，整理暂停。请重新说“开启空闲整理”确认。')
        return
    if action == 'dream_undo':
        display('已撤销上次整理。原话仍保留，有新消息后再整理。')
    budget = state['budget']
    display(f"空闲整理已开启 · 今日自动额度已用 {budget['used']}/{budget['limit'] or 0} 次")
    if not budget['limit']:
        display('还没有可用额度。可以说“把每天的自动任务额度设为 5 次”。')
    elif budget['used'] >= budget['limit']:
        display('今天的自动额度已用完，等额度恢复后再整理。')
    labels = {'done': '已处理', 'pending': '等待空闲', 'requested': '已排队，等手头的事忙完就整理',
              'paused': '已回退', 'failed': '未能整理，可说“重新整理工作摘要”',
              'model_changed': '模型已变化，请重新开启', 'oversize': '单条内容过长，保留原记录'}
    for row in state['queue']:
        display(f"  {row['title']} · {labels[row['status']]}")
    display('说“查看工作摘要”核对结果，或说“关闭空闲整理”。')


def handle_handoff(api, intent, *, display, choose, confirm):
    action, params = intent
    if action.startswith('dream_'):
        return _dream_control(api, action, display, confirm)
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
    if action == 'check_finish':
        options = api('/daily-chat/work', method='POST', body={'action': 'overview'})['works']
        if not options or options[0]['state'] != '当前':
            display('当前没有选中的工作。可以说“查看工作清单”。')
            return
        current = options[0]
        index = choose('这件事接下来怎么安排？', [f"保留《{current['title']}》的进度，继续做", '先放一放', '已经做完，归档'])
        if index in (None, 0):
            display('已保留当前进度。')
            return
        action, params = ('hold' if index == 1 else 'finish'), {'number': current['number']}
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
        snapshot = result.get('snapshot')
        if snapshot:
            display(f"后台整理第 {snapshot['version']} 版 · 截至记录 #{snapshot['through']} · 可说“撤销上次整理”")
        else:
            display('本地摘要 · 可说“开启空闲整理”让模型在空闲时梳理进度。')
        for index, fact in enumerate(result['summary']):
            if snapshot and index == len(snapshot['facts']):
                display('整理后新增 · 以这里的最新要求为准')
            if proposal := fact.get('proposal'):
                display(f"  对应方案 · {proposal['text']}  #{proposal['id']}")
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
            display('已记下。后台任务不受影响。可以直接说下一件事，或说“切回工作名”。')
        else:
            display('可以直接继续。说“这个做完了”可归档。')
    elif action == 'inspect_item' and result['items']:
        if snapshot := result.get('snapshot'):
            display(f"归档摘要 · 截至记录 #{snapshot['through']}")
            for fact in snapshot['facts']:
                display(f"  {fact['section']} · {fact['text']}  #{fact['id']}")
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
            if snapshot := result.get('snapshot'):
                # 尚未整理的更新可能已解决旧版待办，预览优先显示新增内容。
                summary = summary[len(snapshot['facts']):] or summary
                display('已沿用空闲整理设置。说“关闭空闲整理”可停用。')
            latest = {fact['section']: fact for fact in summary}
            labels = ('目标', '未解决', '下一步') if latest.keys() & {'目标', '未解决', '下一步'} else tuple(latest)[-2:]
            for label in labels:
                if label in latest:
                    display(f"  {label} · {latest[label]['text']}")
            display('可以直接继续，或说“查看工作摘要”核对进度和要求。旧工具授权不会转移。')
            return True
        recent = [item for item in items if item['kind'] in ('用户变更', '用户更正', '目标与进度', '任务状态')]
        if items and (not recent or items[-1] != recent[-1]):
            recent.append(items[-1])
        for entry in recent[-3:]:
            display(f"  {entry['kind']} · {' '.join(entry['text'].split())[:120]}")
        display('可以直接继续，或说“查看交接记录”。旧工具授权不会转移。')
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

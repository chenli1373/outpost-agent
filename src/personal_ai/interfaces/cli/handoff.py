"""总会话交接入口。只匹配完整的管理请求。"""
import re
from urllib.parse import urlencode

from ...domain.work_dialogue import parse_turn
from .status import _chat_phase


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
    query = text.rstrip('？?').removeprefix('帮我')
    if re.fullmatch(r'(?:查看|看看|找找|列出|列一下|看一下)?(?:当前|这项|这个|刚才|这次|之前)?(?:工作|任务)?(?:的)?(?:工作成果|交付文件|工作材料|原始材料|产物|成果|生成的文件|做的文件|写的文件|保存的文件|刚保存的文件|稿件|所有版本|历史版本|交办记录)(?:在哪(?:里|儿)?|有哪些|放哪了)?', query) or re.fullmatch(
            r'(?:当前|这项|这个|刚才|这次)(?:工作|任务)?(?:都)?(?:(?:用|参考|生成|交付|做)了(?:哪些|什么)(?:文件|材料|资料|图片)|做得怎么样了|做到哪了|做完了吗)', query):
        return 'outputs', {}
    if re.fullmatch(r'(?:(?:这段|这次|当前|这个)(?:聊天|对话|会话)(?:内容)?(?:请)?(?:不要|别|禁止)(?:再)?(?:被)?(?:拿去|用于|用来|参与|自动)?学习|(?:不要|别)(?:再)?(?:拿|用)(?:这段|这次|当前)(?:聊天|对话|会话)(?:内容)?(?:来|去)?学习)', text):
        return 'dream_private', {}
    for action, expressions in {
        'dream_resume': ('恢复这段对话的学习', '允许学习这段对话', '恢复当前会话学习'),
        'dream_on': ('开启空闲整理', '打开自动整理', '空闲时帮我整理工作摘要', '开启自动整理工作摘要', '有空就帮我整理工作进度'),
        'dream_off': ('关闭空闲整理', '关闭自动整理', '不要自动整理工作摘要', '停止自动整理工作摘要'),
        'dream_status': ('查看空闲整理', '查看整理状态', '工作摘要整理好了吗', '查看自动整理状态', '工作摘要怎么还没整理好', '为什么还没整理工作摘要', '工作摘要整理到哪了'),
        'dream_retry': ('现在整理工作摘要', '整理一下工作摘要', '重新整理工作摘要', '现在整理一下工作进度'),
        'dream_undo': ('撤销上次整理', '撤销上次工作摘要', '回退工作摘要'),
        'dream_history': ('查看整理差异', '上次整理改了什么', '看看工作摘要变化', '摘要哪里变了', '上次整理了什么', '工作摘要有什么变化'),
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


def _show_dream_changes(data, display):
    current, previous = data['current'], data['previous']
    if not current:
        display('当前工作还没有整理好的摘要。说“查看整理状态”了解进度。')
        return
    if previous:
        display(f"工作摘要 · 第 {previous['version']} 版 → 第 {current['version']} 版")
        groups = [('新增', data['added']), ('从摘要中移除', data['removed'])]
        if not any(rows for _, rows in groups):
            display('这次整理没有改动摘要内容。')
    else:
        display(f"工作摘要 · 第 {current['version']} 版，暂无上一版可比较。")
        groups = [('当前内容', current['facts'])]
    example = None
    for label, rows in groups:
        if rows:
            display(label)
        for row in rows:
            example = example or row['id']
            display(f"  {row['section']} · #{row['id']} · {row['text']}")
            if proposal := row.get('proposal'):
                display(f"    选中的方案 · #{proposal['id']} · {proposal['text']}")
    if example:
        display(f'原始记录仍保留。说“查看原文 {example}”核对，或说“撤销上次整理”。')


def _dream_control(api, action, display, confirm):
    def request(name, **fields):
        return api('/main-conversation/dreaming', method='POST', body={'action': name, **fields})

    if action == 'dream_resume':
        state = request('dream_status')
        if not state.get('private'):
            display('当前对话没有禁止学习。')
            return
        if state.get('source_private'):
            display('接续来源仍禁止学习。请先打开原会话恢复学习，或开始空白对话。')
            return
        if confirm('恢复后可从这段对话归纳重复做法，空闲整理仍需另开。输入“确认”恢复，回车取消 › '):
            request(action, confirmation=state['confirmation'])
            display('已恢复当前对话的做法归纳。空闲整理仍关闭。')
        return
    if action == 'dream_on':
        state = request('dream_status')
        if state.get('private'):
            display('当前对话已禁止学习。想重新允许，请先说“恢复这段对话的学习”。')
            return
        if state.get('enabled') and state.get('matches'):
            display('空闲整理已经开启，当前进度和暂停的工作都保持不变。说“查看整理状态”可以核对。')
            return
        display(f"空闲 5 分钟后，{state['model']} 会分项整理本会话及接续会话中的工作对话，包括已有记录和归档工作。")
        display('只发送工作文字，不附带图片、文件或工具权限。每批占用一次共享自动额度，关闭时清除本会话的模型摘要。')
        if not confirm('输入“确认”开启，回车取消 › '):
            return
        state = request(action, confirmation=state['confirmation'])
    else:
        state = request(action)
    if state.get('private'):
        display('已停止从这段对话和接续它的会话归纳做法、生成后台摘要，并清除相关模型摘要。')
        display('原聊天保留，仍可用于当前回复和手动回顾。单独保存的偏好和已交办任务的学习设置不变。')
        display('可以说“恢复这段对话的学习”，或开始空白对话。')
        return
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
    labels = {'suggestions': '已整理，有重复认可的做法。说“查看记忆建议”核对，确认后才会记住',
              'done': '已处理', 'pending': '等待空闲', 'requested': '已排队，等手头的事忙完就整理',
              'running': '正在整理', 'uncertain': '上次整理中断，可能已扣费。已暂停，想再试可说“重新整理工作摘要”',
              'paused': '已回退', 'failed': '未能整理，可说“重新整理工作摘要”',
              'sensitive': '已跳过可能含有凭据的内容，原记录仍保留',
              'model_changed': '模型已变化，请重新开启', 'oversize': '单条内容过长，保留原记录'}
    if budget['used'] >= (budget['limit'] or 0):
        labels['pending'] = labels['requested'] = '已排队，等待自动额度恢复，无需重复提交'
    for row in state['queue']:
        description = labels[row['status']]
        if count := row.get('candidate_count'):
            description = f'{count} 条做法等你确认'
            if conflicts := row.get('conflict_count'):
                description += f'，其中 {conflicts} 条也有反例，需要说明适用条件'
            description += '。说“查看记忆建议”核对来源，确认前不会改变做法。'
        display(f"  {row['title']} · {description}")
    display('说“查看工作摘要”核对结果，问“上次整理改了什么”，或说“关闭空闲整理”。')


def handle_handoff(api, intent, *, display, choose, confirm):
    action, params = intent
    if action == 'outputs':
        data = api('/main-conversation/work-outputs')
        tasks, drafts = data['tasks'], data.get('drafts', [])
        if drafts:
            numbers = {item['id']: item['version'] for item in drafts}
            latest = {item['root']: item['id'] for item in drafts}
            for item in drafts:
                origin = f" · 根据第{numbers[item['base']]}版修改" if item['base'] in numbers else ''
                tag = ' · 最新' if latest[item['root']] == item['id'] else ''
                display(f"第{item['version']}版{origin}{tag}  {item['title']}")
                if item.get('saved'):
                    display('  上次保存到 ' + item['saved'])
            display('可以说“看看第一版”“把最新版改短一点”或“保存最新版”。')
        if not tasks and not drafts:
            display('这件事还没有可查的交办记录。如果是在别的会话做的，可以说“继续上一个会话的工作”。')
        for task in tasks:
            display(f"任务 #{task['id']} · {_chat_phase(task)}")
            for file in task['files']:
                label = f"第{file['version']}版"
                base = f" · 根据第{file['base']}版修改" if file['base'] else ''
                if file['latest']:
                    display(f"  {label} · 最新交付{base}  {file['path']}")
                else:
                    display(f"  {label} · 历史版本{base}  {file['name']}")
            if task.get('delivery_issue'):
                display('  有文件未能交付。请在原任务里核对保存位置和同名文件。')
            elif task.get('capture_issue'):
                display('  有文件写入后未能核实。请先检查原任务中的文件再使用。')
            elif not task['files']:
                display('  暂无文件交付记录。' if task['status'] != 'completed' else '  没有单独交付文件，可以查看任务中的回复。')
            for item in task['inputs']:
                names = item['names'] + ([f"{item['images']} 张图片"] if item['images'] else [])
                display('  提交的材料  ' + '、'.join(names))
        return
    if action == 'dream_history':
        return _show_dream_changes(api('/main-conversation/dreaming/history'), display)
    if action.startswith('dream_'):
        return _dream_control(api, action, display, confirm)
    if action in ('current', 'previous', 'choose'):
        options = api('/main-conversation/work-options?' + urlencode(params))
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
        options = api('/main-conversation/work', method='POST', body={'action': 'overview'})['works']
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
    result = api('/main-conversation/work', method='POST', body={'action': action, **params})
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
            text = ' '.join(entry['text'].split())[:120]
            if entry['kind'] == '任务状态':
                text = re.sub(r'^(任务 #\d+ · )([a-z_]+)', lambda m: m[1] + _chat_phase({'status': m[2]}), text)
            display(f"  {entry['kind']} · {text}")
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


def _show_version(api, selected, display):
    message = selected['id']
    path = (f"/main-conversation/work-files/{selected['task']}/{message}" if selected.get('task')
            else f'/main-conversation/drafts/{message}')
    display(f"{selected['title']} · 第{selected['version']}版\n" + api(path)['content'])


def select_version(api, intent, *, choose, display, viewed=None):
    from ...domain.work_versions import version_index
    action, ref = intent
    data = api('/main-conversation/work-outputs')
    versions = list(data.get('drafts', []))
    for task in data.get('tasks', []):
        for file in task['files']:
            if file['kind'] == 'runtime_script_bundle':
                continue
            versions.append(dict(file, task=task['id'], root=(task['id'], file['root']),
                                 title=f"{file['name']} · 任务 #{task['id']}"))
    latest = {}
    for row in versions:
        latest[row['root']] = row['version']
    candidates = [row for row in versions if row['version'] == version_index(ref, latest[row['root']])]
    if not candidates:
        display('当前工作没有找到这个版本。可以说“查看工作成果”核对已有版本。')
        return
    scope = tuple(data.get('scope', ()))
    previous = (viewed or {}).get(scope)
    def pick(title, items):
        return choose(title, [f"{row['title']} · 第{row['version']}版" for row in items])

    if action == 'others':
        if len(candidates) < 3:
            display('当前工作没有另外两份可查看的文字稿。可以说“查看工作成果”。')
            return
        if previous not in latest or len(candidates) != 3:
            if len(candidates) == 3:
                skip = pick('这次要跳过哪一份？', candidates)
                if skip is None:
                    return
                previous = candidates[skip]['root']
            else:
                selected = []
                for title in ('先看哪一份？', '另一份呢？'):
                    index = pick(title, candidates)
                    if index is None:
                        return
                    selected.append(candidates.pop(index))
                candidates = selected
                previous = None
        for item in candidates:
            if item['root'] != previous:
                _show_version(api, item, display)
        return
    index = 0
    if len(candidates) > 1:
        index = pick('你说的是哪一份？', candidates)
        if index is None:
            return
    selected = candidates[index]
    message = selected['id']
    label = f"第{selected['version']}版"
    if action == 'view':
        _show_version(api, selected, display)
        if viewed is not None:
            viewed[scope] = selected['root']
        return
    if task_id := selected.get('task'):
        path = f'/main-conversation/work-files/{task_id}/{message}'
        if action == 'revise':
            model = api(f'/runtime/tasks/{task_id}/models')['current'] or {}
            if not model.get('configuration'):
                display('请先在原任务中确认模型，再继续修改。')
                return
            display(f"将把《{selected['name']}》{label}和修改要求发给原任务的模型 {model['model']}（{model['endpoint']}），沿用任务历史。新稿单独保存，原文件不动。")
            if choose('要继续吗？', ['返回', '确认并另存新版']) == 1:
                return {'path': path + '/revise', 'configuration': model['configuration']}
        elif action == 'save':
            display('这是任务交付的文件。' + ('保存位置 ' + selected['path'] if selected['latest'] else '可说“查看' + label + '”核对历史正文。'))
        return
    if action == 'save':
        result = api(f'/main-conversation/drafts/{message}/save', method='POST')
        display(f"{label}已另存到 {result['path']}")
    else:
        display(f"以{label}为底稿，原来的版本都会保留。")
        return message

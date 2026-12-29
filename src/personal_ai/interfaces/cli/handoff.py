"""只展示并确认结构化的总会话交接提案。"""
import re
from urllib.parse import urlencode

from .status import _chat_phase


def _display_works(display, works):
    for item in works:
        note = ' · ' + item['note'] if item['note'] else ''
        display(f"  #{item['number']} · {item['state']} · {item['title']}{note}")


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
        display('切换会话后仍会整理。只发送工作文字，不附带图片、文件或工具权限。关闭时清除本会话的模型摘要。')
        display('每批占用一次共享自动额度。每天最多使用约四分之一，至少留一次给其他任务。')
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
    background = state.get('background')
    if background:
        display(f"今日整理额度已用 {background['used']}/{background['limit']} 次，目前可用 {background['remaining']} 次。")
    if not budget['limit']:
        display('还没有可用额度。可以说“把每天的自动任务额度设为 5 次”。')
    elif budget['used'] >= budget['limit']:
        display('今天的自动额度已用完，等额度恢复后再整理。')
    labels = {'suggestions': '已整理，有重复认可的做法。说“查看记忆建议”核对，确认后才会记住',
              'done': '已处理', 'pending': '等待空闲', 'requested': '已排队，等手头的事忙完就整理',
              'running': '正在整理', 'uncertain': '上次整理中断，可能已扣费。已暂停，想再试可说“重新整理工作摘要”',
              'paused': '已暂停，等待新内容或手动重试', 'failed': '未能整理，可说“重新整理工作摘要”',
              'sensitive': '已跳过可能含有凭据的内容，原记录仍保留',
              'model_changed': '模型已变化，请重新开启', 'oversize': '单条内容过长，保留原记录'}
    if budget['used'] >= (budget['limit'] or 0) or (background and not background['remaining']):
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


def handle_handoff(api, intent, *, display, choose, confirm, message_id=None):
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
    if action in ('remove', 'clear') and not confirm('仅移除此会话的交接引用，保留原聊天。输入“确认”继续，回车取消 › '):
        return
    if message_id is not None:
        params = dict(params, message_id=message_id)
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
    elif params.get('next_topic'):
        _display_works(display, result['works'])
        display('可以直接继续。' if result['works'][-1]['state'] == '当前' else '已记下。后台任务不受影响。')
    elif action in ('reference', 'unreference'):
        display('已引用到当前工作。' if action == 'reference' else '已取消引用。')
    elif action in ('overview', 'archives', 'undo_finish', 'wait', 'review', 'start', 'focus', 'hold', 'finish', 'cancel_item'):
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
        if choose(f'将{label}另存到电脑？', ['取消', '确认另存']) != 1:
            return
        result = api(f'/main-conversation/drafts/{message}/save', method='POST')
        display(f"{label}已另存到 {result['path']}")
    else:
        display(f"以{label}为底稿，原来的版本都会保留。")
        return message

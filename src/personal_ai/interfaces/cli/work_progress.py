"""工作进展的终端展示和确认，所有执行都交由已有服务处理。"""
from .status import _chat_phase


def handle_work_progress(call, prompt, *, choose, display, clean, previous=None):
    result = call('/runtime/work-progress/dialogue', method='POST', body={'prompt': prompt, **({'previous': previous} if previous else {})})
    intent = result['intent']
    display(clean(result['message']))
    if intent == 'reply':
        return dict(original=result['original'], draft=result['message']) if len(result['message']) <= 8000 else None
    if intent == 'approve':
        items = call('/runtime/todo')
        for item in items:
            review_decision(item, call, choose, display, clean)
        if not items:
            display('暂无待处理事项。')
        return
    if intent == 'handoff':
        for item in result.get('handoffs', []):
            details = [item['goal'], *item['confirmed_requirements']]
            details.extend('不包含 · ' + line for line in item['excluded_content'])
            details.extend('待确认 · ' + line for line in item['open_questions'])
            if choose('开始处理这份交接？', ['稍后处理', '开始工作'], details=list(map(clean, details))) == 1:
                reply = call(f"/runtime/work-progress/{item['id']}/start", method='POST', body={'revision': item['updated_at']})
                display(f"已创建工作 #{reply['task_id']}。")
        return
    rows = result['candidates']
    for row in rows:
        display(clean(f"#{row['id']} · {row['title']} · {_chat_phase(row)}"))
        if row.get('focused'):
            display('当前工作')
        if row.get('project_label'):
            display(clean('所属项目 · ' + row['project_label']))
        if row.get('completed_steps'):
            display(clean('已完成 · ' + '、'.join(row['completed_steps'])))
        if row.get('blocker'):
            display('暂时受阻，可说“查看待处理事项”核对原因。')
        if row.get('result_summary'):
            display(clean(row['result_summary']))
        if row.get('next_step'):
            display(clean('下一步 · ' + row['next_step']))
        for delivery in row['deliveries']:
            display(clean(f"产物 #{delivery['artifact_id']} · 第 {delivery['version']} 版 · {delivery['channel']} · {delivery['status']}"))
        for source in row.get('sources', []):
            display(clean(f"来自主会话 {source['session_id']} · {source['goal']}"))
            if source['excluded_content']:
                display(clean('排除内容 · ' + '、'.join(source['excluded_content'])))
    if intent in ('create', 'route'):
        if choose('作为新工作开始？', ['暂不创建', '确认新建工作'], details=[clean(prompt)]) == 1:
            reply = call('/runtime/tasks', method='POST', body={'prompt': prompt, 'mode': 'background', 'from_work_progress': True})
            display(f"已创建工作 #{reply['task_id']}。")
        return
    action = {'pause':'暂停', 'resume':'继续', 'retry':'重试', 'cancel':'取消工作', 'update':'补充要求', 'focus':'设为当前工作'}.get(intent)
    if action and rows:
        labels = [clean(f"{action} · #{r['id']} {r['title']}") for r in rows]
        index = choose('确认这次操作', ['暂不操作', *labels])
        if index:
            row = rows[index - 1]
            reply = call('/runtime/work-progress/confirm', method='POST', body=dict(
                prompt=prompt, task_id=row['id'], action=intent, confirmed=True, revision=row['updated_at']))
            display(clean(reply['message']))


def review_decision(item, call, choose, display, clean):
    number, kind = item['task_id'], item['type']
    path = f'/runtime/tasks/{number}'
    title = clean(f"#{number} · {item['missing']}")
    display(title)
    if kind in ('runtime_web_approval', 'runtime_local_approval'):
        local = kind == 'runtime_local_approval'
        request = call(path).get('pending_local_approval' if local else 'pending_web_approval')
        if not request or request['id'] != item['request_id']:
            display('这项申请已变化，请重新查看。')
            return
        targets = request.get('urls') or [request.get('title') or request.get('query') or request.get('url')]
        if not all(targets):
            display('尚未取得完整操作范围，暂不授权。')
            return
        once = not (request.get('urls') or request.get('need_content'))
        choice = choose(title, ['稍后决定', '仅允许这一次' if once else '允许本任务联网 30 分钟', '拒绝'],
                        details=list(map(clean, targets)))
        if choice not in (1, 2):
            return
        action = 'local-approval' if local else 'web-approval'
        call(f'{path}/{action}', method='POST', body=dict(request_id=request['id'], approved=choice == 1, once=once))
    elif kind == 'runtime_write_approval':
        proposal = call(path).get('pending_write_approval')
        if not proposal or proposal['tool_record_id'] != item['tool_record_id']:
            display('文件改动已变化，请重新核对。')
            return
        display(clean(proposal['diff']))
        choice = choose(title, ['稍后决定', '允许覆盖', '保留原文件'], details=[clean(proposal['path'])])
        if choice not in (1, 2):
            return
        action = 'approve-write' if choice == 1 else 'reject-write'
        call(f"{path}/{action}/{item['tool_record_id']}", method='POST')
    elif kind == 'runtime_recovery':
        if choose(title, ['稍后处理', '重新接管工作'], details=['原先暂停的工作会保持暂停。']) != 1:
            return
        call(path + '/recover', method='POST')
    else:
        display(clean(item.get('action') or '请核对原任务记录。'))
        return
    display('已处理这项请求。')

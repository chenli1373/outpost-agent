"""终端待办审批。"""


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

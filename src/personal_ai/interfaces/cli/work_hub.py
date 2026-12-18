"""工作总会话的终端展示和确认，所有执行都交由已有服务处理。"""
from .status import _chat_phase


def handle_work_hub(call, prompt, *, choose, display, clean):
    result = call('/runtime/work-hub/dialogue', method='POST', body={'prompt': prompt})
    intent = result['intent']
    display(clean(result['message']))
    if intent == 'approve':
        items = call('/runtime/todo')
        for item in items:
            display(clean(f"{item['missing']} · /tasks {item['task_id']}"))
        if not items:
            display('暂无待处理事项。')
        return
    if intent == 'handoff':
        for item in result.get('handoffs', []):
            details = [item['goal'], *item['confirmed_requirements']]
            details.extend('待确认 · ' + line for line in item['open_questions'])
            if choose('开始处理这份交接？', ['稍后处理', '开始工作'], details=list(map(clean, details))) == 1:
                reply = call(f"/runtime/work-hub/{item['id']}/start", method='POST', body={'revision': item['updated_at']})
                display(f"已创建工作 #{reply['task_id']}。")
        return
    rows = result['candidates']
    for row in rows:
        display(clean(f"#{row['id']} · {row['title']} · {_chat_phase(row)}"))
        if row.get('result_summary'):
            display(clean(row['result_summary']))
        if row.get('next_step'):
            display(clean('下一步 · ' + row['next_step']))
        for delivery in row['deliveries']:
            display(clean(f"产物 #{delivery['artifact_id']} · 第 {delivery['version']} 版 · {delivery['channel']} · {delivery['status']}"))
        for source in row.get('sources', []):
            display(clean(f"来自日常聊天 {source['session_id']} · {source['goal']}"))
            if source['excluded_content']:
                display(clean('排除内容 · ' + '、'.join(source['excluded_content'])))
    if intent in ('create', 'route'):
        if choose('作为新工作开始？', ['暂不创建', '确认新建工作'], details=[clean(prompt)]) == 1:
            reply = call('/runtime/tasks', method='POST', body={'prompt': prompt, 'mode': 'background'})
            display(f"已创建工作 #{reply['task_id']}。")
        return
    action = {'pause':'暂停', 'resume':'继续', 'retry':'重试', 'cancel':'取消工作', 'update':'补充要求'}.get(intent)
    if action and rows:
        labels = [clean(f"{action} · #{r['id']} {r['title']}") for r in rows]
        index = choose('确认这次操作', ['暂不操作', *labels])
        if index:
            row = rows[index - 1]
            reply = call('/runtime/work-hub/confirm', method='POST', body=dict(
                prompt=prompt, task_id=row['id'], action=intent, confirmed=True, revision=row['updated_at']))
            display(clean(reply['message']))

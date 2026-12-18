"""工作总会话只路由和展示摘要，执行及权限留给 Runtime。"""
import re

from datetime import datetime, timedelta

from .intent import parse


ACTIONS = {
    'pause': ('暂停', {'running', 'pending'}),
    'resume': ('继续', {'paused'}),
    'retry': ('重试', {'failed', 'interrupted'}),
    'cancel': ('取消', {'paused', 'running', 'pending', 'blocked', 'awaiting_user'}),
    'update': ('补充要求', {'completed'}),
}
TERMINAL = {'completed', 'cancelled', 'succeeded'}


def classify(text):
    shared = parse(text)
    if re.search('先别|不想|别再|暂不|假如|如果|要不要|怎么做|如何|只讨论|是否应该|(?:不|别|不要|不用|先不)(?:再)?(?:创建|新建|继续|取消|暂停|执行|恢复|开始|重试|批准)', text) or shared.action == 'hold':
        return 'discuss'
    if re.search('审批|批准|同意|等我确认|待我处理|待确认|需要我确认', text):
        return 'approve'
    if re.search('改成|改为|补充要求|追加要求|改一下|改短|再短|缩短|精简一下|改长|换个说法', text) and not re.search('怎么|如何|是否|能否', text):
        return 'update'
    if re.search('汇总|总结所有|合并结果|整体结果', text):
        return 'summarize'
    if re.search('交接|交过来', text):
        return 'handoff'
    if re.search('有哪些|什么工作|当前工作|工作状态|进度|查看|看看|在哪|怎么样|到哪|完成了吗|产物|交付|来源|哪些任务|做完了没|结果|状态|有什么|怎么办', text) or shared.action == 'history':
        return 'inspect'
    for intent, words in [('pause', '暂停|先停|停一下'), ('cancel', '取消|停止这项'),
                          ('retry', '重试|再试一次'),
                          ('resume', '恢复|继续|接着做|接着干'),
                          ('create', '创建|新建|开始做|帮我做|请做|整理|写一份|开发|生成|起草|制作')]:
        if re.search(words, text):
            return intent
    return 'create' if shared.action == 'work' else 'route'


def preview(text, tasks, runtime, *, suggestion=None):
    intent = suggestion or classify(text)
    ids = {int(n) for n in re.findall(r'(?:#|任务编号|任务)\s*([0-9]{1,19})', text)}
    rows = [t for t in tasks if t['id'] in ids] if ids else tasks
    if not ids and '昨天' in text:
        yesterday = datetime.now().date() - timedelta(days=1)
        rows = [t for t in rows if datetime.fromisoformat(t['updated_at']).astimezone().date() == yesterday]
    if intent in ('create', 'discuss', 'approve', 'handoff'):
        rows = []
    elif intent == 'summarize' or '已完成' in text or '做完的' in text:
        rows = [t for t in rows if t['status'] == 'completed']
    elif intent == 'inspect' and not (ids or re.search('产物|交付|来源|结果|全部|完成了吗|做完了没', text)):
        rows = [t for t in rows if t['status'] not in TERMINAL]
        for phrase, status in [('暂停', 'paused'), ('运行中', 'running'), ('阻塞', 'blocked'), ('失败', 'failed')]:
            if phrase in text:
                rows = [t for t in rows if t['status'] == status]
                break
    elif intent == 'route':
        rows = [t for t in rows if t['status'] not in TERMINAL]
    # 先定位指代对象再检查状态，避免误把更早的可操作任务当成刚才那项。
    recent = re.fullmatch(r'(?:请|帮我|麻烦|把|先|再|给我|暂停|继续|恢复|取消|重试|接着做|查看|看看)*'
                          r'(?:最近|上次|刚才|上一项|上一个|最新)(?:的|那项|那个|一项|一个|工作|任务|结果|进度|一下|吧|[ ，。！？?])*', text)
    if rows and not ids and recent:
        rows = rows[:1]
    elif rows and not ids:
        target = re.sub(r'^(?:请|帮我|麻烦|把|先|再|给我|暂停|继续|恢复|取消|重试|接着做|昨天的?|这个|那个|这项|那项|刚才的?|上次的?)+', '', text)
        target = re.sub(r'(?:工作|任务|一下|[了吧。！？? ])+$', '', target)
        terms = runtime._reference_terms(target)
        matches = [t for t in rows if any(term in (t['title']+' '+(t['project_label'] or '')).lower() for term in terms)]
        if matches or (intent in {'pause','resume','cancel','retry'} and terms and not re.search('保留|不要|继续|暂停|取消|重试|恢复|接着|最近|上一个|执行|处理', target)):
            rows = matches
    if intent in ACTIONS:
        rows = [t for t in rows if t['status'] in ACTIONS[intent][1]]
    with_results = sum(t["has_artifacts"] for t in rows)
    count = len(rows)
    rows = rows[:8]
    for task in rows:
        plan = runtime.resume_plan(task['id'])
        task['resume_state'] = plan['status']
        task['blocker'] = (plan['next_step'] or {}).get('failure_category')
        task['steps_done'] = plan['completed_count']
        task['next_step'] = (plan['next_step'] or {}).get('title')
        task['deliveries'] = [{'artifact_id': d['artifact_id'], 'channel': d['channel_text'],
                               'status': '已保存在本机' if d['channel']=='local' and d['status']=='sent' else d['status_text'],
                               'version': d['version']}
                              for d in runtime.delivery_summary(task['id'])[-3:]]
    if rows and (intent == 'summarize' or re.search('结果|完成|产物|做完', text)):
        with runtime.store.session() as db:
            for row in rows:
                if row['status'] == 'completed':
                    answer = db.execute('''SELECT substr(content,1,240) FROM runtime_messages WHERE session_id=?
                        AND role='assistant' AND content<>'' ORDER BY id DESC LIMIT 1''', (row['session_id'],)).fetchone()
                    row['result_summary'] = answer[0] if answer else None
    messages = {'create': '确认后将按这段要求新建工作。', 'approve': '请核对具体操作和影响，再决定是否允许。',
                'discuss': '没有更改任何工作。可以在日常聊天中讨论方案。',
                'route': '这是新工作吗？也可以补充要继续或查看的工作名称。', 'handoff': '请核对从日常聊天交来的要求。',
                'inspect': f'找到 {count} 项工作。', 'summarize': f'已完成 {count} 项，其中 {with_results} 项有产物。'}
    if intent in ACTIONS:
        messages[intent] = f'请选择要{ACTIONS[intent][0]}的工作。' if rows else '没有找到当前能这样操作的工作。请查看进度或待处理事项。'
    return dict(space='work', session_role='work_hub', intent=intent, prompt=text, candidates=rows,
                message=messages[intent] + (' 这里只列出最近 8 项。' if count > 8 else ''),
                requires_confirmation=intent in ACTIONS or intent in ('create', 'route', 'approve', 'handoff'))

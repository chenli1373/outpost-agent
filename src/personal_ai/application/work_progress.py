"""工作进展只路由和展示摘要，执行及权限留给 Runtime。"""
import re

from datetime import datetime, timedelta
from hashlib import sha256
import json

from .conversation_hardening import ConversationLedger
from ..persistence.database import StateConflict


ACTIONS = {
    'pause': ('暂停', {'running', 'pending'}),
    'resume': ('继续', {'paused'}),
    'retry': ('重试', {'failed', 'interrupted'}),
    'cancel': ('取消', {'paused', 'running', 'pending', 'blocked', 'awaiting_user'}),
    'update': ('补充要求', {'completed', 'running'}),
    'focus': ('设为当前工作', {'running', 'paused', 'pending', 'blocked', 'awaiting_user', 'failed', 'interrupted'}),
}
TERMINAL = {'completed', 'cancelled', 'succeeded'}


def preview(text, tasks, runtime, *, suggestion, route=None):
    """Only resolve a model-supplied selector against the authorized task snapshot."""
    intent = suggestion
    rows = [] if intent in {'create', 'approve', 'handoff'} else [dict(t) for t in tasks]
    if route:
        target = route.target.strip()
        if target:
            number = re.fullmatch(r'#?([1-9][0-9]{0,18})', target)
            if number:
                rows = [t for t in rows if t['id'] == int(number[1])]
            else:
                rows = [t for t in rows if target.casefold() in t['title'].partition('\n')[0].casefold()
                        or target.casefold() in (t.get('project_label') or '').casefold()]
        if route.days_ago is not None:
            day = datetime.now().date() - timedelta(days=route.days_ago)
            rows = [t for t in rows if datetime.fromisoformat(t['updated_at']).astimezone().date() == day]
        # Locate the referent before state filtering: never substitute another actionable task.
        if route.scope == 'focused':
            rows = [t for t in rows if t.get('focused')]
        elif route.scope == 'previous':
            rows = sorted((t for t in rows if t.get('focus_order') and not t.get('focused')),
                          key=lambda t: t['focus_order'], reverse=True)[:1]
        elif route.scope == 'latest':
            rows = rows[:1]
        if route.state == 'active':
            rows = [t for t in rows if t['status'] not in TERMINAL]
        elif route.state:
            rows = [t for t in rows if t['status'] == route.state]
    if intent == 'summarize':
        rows = [t for t in rows if t['status'] == 'completed']
    if intent in ACTIONS:
        rows = [t for t in rows if t['status'] in ACTIONS[intent][1]]
    with_results = sum(t["has_artifacts"] for t in rows)
    count = len(rows)
    rows = rows[:8]
    for task in rows:
        plan = runtime.resume_plan(task['id'])
        task['resume_state'] = plan['status']
        task['blocker'] = (plan['next_step'] or {}).get('failure_category')
        task['step_count'] = plan['total_count']
        task['completed_steps'] = [step['title'] for step in plan['steps'] if step['status'] == 'completed'][-3:]
        task['steps_done'] = plan['completed_count']
        task['next_step'] = (plan['next_step'] or {}).get('title')
        task['deliveries'] = [{'artifact_id': d['artifact_id'], 'channel': d['channel_text'],
                               'status': '已保存在本机' if d['channel']=='local' and d['status']=='sent' else d['status_text'],
                               'version': d['version'], 'created_at': d['started_at'], 'target': d['target'] if d['channel']=='local' else d['channel_text']}
                              for d in runtime.delivery_summary(task['id'])[-3:]]
    if rows:
        with runtime.store.session() as db:
            for row in rows:
                row['artifacts'] = [dict(a) for a in db.execute('''SELECT id,version,kind,created_at,status FROM runtime_artifacts
                    WHERE task_id=? AND kind IN ('runtime_response','runtime_file') ORDER BY id DESC LIMIT 3''', (row['id'],))]
                row['archived_result'] = row['status'] == 'completed'
                row['task_scope'] = f"task:{row['id']}"
                reason = db.execute('SELECT reason FROM runtime_attempts WHERE task_id=? ORDER BY number DESC LIMIT 1', (row['id'],)).fetchone()
                if reason and row['status'] in ('blocked','failed','interrupted'):
                    row['blocker'] = row['blocker'] or reason[0]
    if rows and intent in {'inspect', 'summarize'}:
        with runtime.store.session() as db:
            for row in rows:
                if row['status'] == 'completed':
                    answer = db.execute('''SELECT substr(content,1,240) FROM runtime_messages WHERE session_id=?
                        AND role='assistant' AND content<>'' ORDER BY id DESC LIMIT 1''', (row['session_id'],)).fetchone()
                    row['result_summary'] = answer[0] if answer else None
    messages = {'create': '确认后将按这段要求新建工作。', 'approve': '请核对具体操作和影响，再决定是否允许。',
                'handoff': '请核对从主会话交来的要求。',
                'inspect': f'找到 {count} 项工作。', 'summarize': f'已完成 {count} 项，其中 {with_results} 项有产物。'}
    if intent == 'inspect' and not count:
        messages[intent] = ('没有符合这次查询的工作。' if tasks else '目前还没有工作。直接告诉我想做什么，我会在这里跟进。')
        if any(t['status'] == 'completed' for t in tasks):
            messages[intent] += ' 可以到「工作成果」查看已完成的内容。'
    if intent in ACTIONS:
        messages[intent] = f'请选择要{ACTIONS[intent][0]}的工作。' if rows else '没有找到当前能这样操作的工作。请查看进度或待处理事项。'
    if intent == 'update' and rows:
        messages[intent] = '请选择要补充的工作。沿用原有权限，新增材料或外发需要另行核对。'
    return dict(space='work', session_role='work_progress', intent=intent, prompt=text, candidates=rows,
                message=messages[intent] + (' 这里只列出最近 8 项。' if count > 8 else ''),
                requires_confirmation=intent in ACTIONS or intent in ('create', 'approve', 'handoff'))


class WorkConfirmation:
    """A preview belongs to one input channel, one conversation and one visible reply."""

    def __init__(self, store, owner, session_id):
        self.ledger = ConversationLedger(store)
        self.owner = owner
        self.session_id = session_id
        self.key = f'work:{owner}:{session_id}'

    def offer(self, plan, message_id):
        rows = {str(row['id']): row['updated_at'] for row in plan['candidates']}
        self.ledger.record_pending(context_id=self.key, owner=self.owner, conversation_id=self.session_id,
            kind='approval', candidates={'action': plan['intent'], 'tasks': rows, 'prompt': plan['prompt']},
            prompt_digest=sha256(plan['prompt'].encode()).hexdigest(), expected_revision=str(message_id))

    def claim(self, action, task, message_id, *, prompt=None, revision=None):
        pending = self.ledger.peek_pending(self.key, expected_revision=str(message_id))
        if pending is None:
            raise StateConflict('操作已处理或过期，请重新查看工作进度。')
        proposal = json.loads(pending['candidates'])['items']
        expected = proposal['tasks'].get(str(task))
        focus = action == 'focus' and proposal['action'] == 'inspect'
        if (not expected or (not focus and proposal['action'] != action)
                or (revision is not None and revision != expected)
                or (prompt is not None and not focus and proposal['prompt'] != prompt.strip())):
            raise StateConflict('操作和上次核对的内容不一致，请重新确认。')
        if not self.ledger.consume_pending(self.key, expected_revision=str(message_id)):
            raise StateConflict('这次操作已处理，请查看最新进度。')
        return proposal['prompt'], expected

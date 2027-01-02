"""Main 展示投影。只读原始派发和执行证据，不解析回复文本，不进入模型上下文。"""
import json
from hashlib import sha256
from pathlib import Path

from ...domain.calls import CORRECTABLE_READ_ERRORS
from ...domain.questions import QUESTION_BLOCKERS, model_question
from ..database import StateConflict
from .session_inputs import SessionInputs
from . import work_identity


# t 为当前任务，o 为同一来源会话中、材料范围有效的首次派发。
WORK_TITLE_SQL = f"""coalesce(nullif(trim(t.session_name),''),
    nullif(trim(json_extract(o.proposal,'$.display_title')),''),
    substr({SessionInputs.TITLE_GOAL_SQL},1,100))"""


def attach_receipts(db, messages, *, include_expired=False):
    ids = {m['id']: m for m in messages if m['role'] == 'assistant' and m['source'] in ('reply', 'work_receipt')}
    if not ids or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='runtime_tasks'").fetchone():
        return
    # 仅处理本页回执。输入、成果均须归属同一个任务；重建材料范围后不再展开旧引用。
    rows = db.execute('''WITH receipts AS (
        SELECT m.id, m.session_id, t.id AS task_id, t.session_name, o.origin, o.position,
               g.state='authorized' AND julianday(g.expires_at)<=julianday('now') AS expired,
               json_extract(first.proposal,'$.display_title') AS display_title,
               json_extract(first.proposal,'$.goal_summary') AS summary, q.status AS queue_status,
               q.task_revision AS queued_revision, coalesce(l.input_id,q.runtime_message_id) AS input_id,
               coalesce((SELECT max(id) FROM runtime_events WHERE task_id=t.id AND type='material_scope_reset'),0) AS boundary
        FROM json_each(?) page JOIN main_conversation_messages m ON m.id=page.value
        JOIN main_work_tasks l ON l.receipt=m.id JOIN runtime_tasks t ON t.id=l.task
        JOIN runtime_permissions g ON g.task_id=t.id AND (g.state='declared' OR
            (g.state='authorized' AND (julianday(g.expires_at)>julianday('now') OR
                (? AND julianday(g.expires_at)<=julianday('now') AND m.source IN ('reply','work_receipt') AND NOT EXISTS (
                    SELECT 1 FROM main_work_tasks next WHERE next.task=t.id AND next.receipt>m.id)))))
        LEFT JOIN work_receipt_queue rq ON rq.receipt=m.id
        LEFT JOIN runtime_input_queue q ON q.id=rq.queue_id AND q.task_id=t.id AND q.source='local'
        LEFT JOIN work_dispatch_operations o ON o.receipt=m.id AND o.status='accepted'
        LEFT JOIN work_dispatch_sequences d ON d.owner=m.session_id AND d.task=t.id
        LEFT JOIN work_dispatch_operations first ON first.receipt=d.first_receipt AND first.origin=d.origin
            AND first.status='accepted' AND json_valid(first.proposal)
        WHERE t.session_deleted_at IS NULL AND NOT t.session_archived
          AND (rq.queue_id IS NULL OR q.id IS NOT NULL)
    ), bindings AS (
        SELECT r.*, (SELECT json_extract(e.detail,'$.task_revision') FROM runtime_events e
            WHERE e.task_id=r.task_id AND e.type='user_message' AND e.id>r.boundary
              AND json_extract(e.detail,'$.input_id')=r.input_id ORDER BY e.id LIMIT 1) AS revision
        FROM receipts r
    ) SELECT b.*, a.id AS artifact_id, a.version,
        (SELECT json_object('receipt',n.receipt,'artifact',n.artifact,'reply',x.reply,'state',x.state)
         FROM work_notice_state n JOIN work_presentations x ON x.notice=n.message
         WHERE n.task=b.task_id AND n.receipt=b.id AND n.outcome>b.boundary AND n.artifact=a.id
           AND a.status IN ('ready','accepted') AND x.state IN ('ready','card')
         ORDER BY n.outcome DESC LIMIT 1) AS presentation,
        (SELECT m.content FROM runtime_events u
         JOIN runtime_model_calls c ON c.input_event_id=u.id AND c.task_id=b.task_id
         JOIN runtime_events e ON e.task_id=c.task_id AND e.session_id=c.session_id AND e.type='model_turn'
            AND json_extract(e.detail,'$.model_call_id')=c.id
         JOIN runtime_messages m ON m.id=json_extract(e.detail,'$.question_id') AND m.session_id=c.session_id
         WHERE u.task_id=b.task_id AND u.id>b.boundary AND u.type='user_message'
           AND json_extract(u.detail,'$.input_id')=b.input_id AND c.stop_reason='user_input_required'
           AND m.role='assistant' AND m.name='work_question' ORDER BY e.id DESC LIMIT 1) AS question
      FROM bindings b
      LEFT JOIN runtime_artifacts a ON a.task_id=b.task_id AND a.kind='runtime_response' AND a.id=(
        SELECT json_extract(e.detail,'$.artifact_id') FROM runtime_events e
        WHERE e.task_id=b.task_id AND e.type='artifact_written' AND e.id>b.boundary
          AND json_extract(e.detail,'$.task_revision')=b.revision ORDER BY e.id LIMIT 1)
    ''', (json.dumps(list(ids)), include_expired))
    for row in rows:
        revision = row['revision']
        if revision is None and not row['input_id'] and not row['boundary']:
            revision = row['queued_revision']
        if not revision:
            continue
        ref = dict(type='task', task_id=row['task_id'], revision=revision,
                   origin=row['origin'], position=row['position'], queue_status=row['queue_status'],
                   title=row['session_name'] or (None if row['boundary'] else row['display_title']),
                   summary=None if row['boundary'] else row['summary'])
        if row['expired']:
            # 执行授权到期不改变本会话已有的回执。只保留展示信息，不发可访问的产物引用。
            message = ids[row['id']]
            if message['source'] == 'work_receipt':
                from .work_snapshot import revision_artifacts
                names = [a['name'] for a in revision_artifacts(db, row['task_id'], revision)
                         if a.get('name') and a['name'] in message['content']]
                if names:
                    ref['receipt_files'] = list(dict.fromkeys(names))
                    ref['card_only'] = bool(row['presentation'] and json.loads(row['presentation'])['state'] == 'card')
            ref.update(title=None if row['boundary'] else row['display_title'], summary=None)
            ids[row['id']].update(blocks_version=1, space='main', session_id=row['session_id'], blocks=[ref])
            continue
        # Preserve the question on its own receipt, even after the worker resumes.
        if row['question']:
            ref['question'] = question_view(row['question'])
        if row['presentation']:
            ref['presentation'] = json.loads(row['presentation'])
        blocks = [ref]
        if row['artifact_id']:
            blocks.append(dict(type='artifact', task_id=row['task_id'], revision=revision,
                               artifact_id=row['artifact_id'], version=row['version']))
        ids[row['id']].update(blocks_version=1, space='main', session_id=row['session_id'], blocks=blocks)


def question_view(text):
    parsed = model_question(text, marked_only=True)
    if not parsed:
        return dict(text=text, choices=[])
    return dict(text=text, title=parsed.title, choices=parsed.choices, context=parsed.context)


def editable_status(status, reason):
    return (status in ('running', 'completed', 'context_limit') or
            (status == 'blocked' and reason in QUESTION_BLOCKERS | {'file_delivery_missing'}) or
            (status == 'failed' and reason in CORRECTABLE_READ_ERRORS))


def requirement_history(db, owner, task_id):
    """按已参与工作的本机回执定位输入，不读取 Worker 拼装后的提示或外部渠道队列。"""
    links = json.dumps(work_identity.linked_receipts(db, owner, task_id))
    messages = [dict(row) for row in db.execute('''SELECT m.id,m.role,m.source,m.created_at,m.session_id,
            json_extract(o.proposal,'$.replace_current') AS replacement,
            o.proposal
        FROM main_work_tasks l JOIN main_conversation_messages m ON m.id=l.receipt
        JOIN work_dispatch_operations o ON o.receipt=l.receipt AND o.status='accepted'
        JOIN main_conversation_messages u ON u.id=o.origin AND u.session_id=m.session_id AND u.role='user'
        WHERE l.task=? AND (m.session_id=? OR m.id IN (SELECT value FROM json_each(?)))
          AND json_valid(o.proposal) ORDER BY m.id''', (task_id, owner, links))]
    attach_receipts(db, messages)
    if not any('blocks' in m for m in messages):
        raise KeyError(task_id)
    events = db.execute('''SELECT type,detail,created_at FROM runtime_events WHERE task_id=? AND type IN
        ('user_message','task_revision_applied','input_superseded','generation_replaced')
        AND id>coalesce((SELECT max(id) FROM runtime_events WHERE task_id=? AND type='material_scope_reset'),0)
        ORDER BY id''', (task_id, task_id))
    inputs, evidence = {}, {}
    for event in events:
        data = json.loads(event['detail'])
        key = data.get('input_id')
        if event['type'] == 'user_message' and key:
            inputs[key] = data.get('task_revision')
        revision = inputs.get(key)
        if not revision:
            continue
        record = evidence.setdefault(revision, {})
        if event['type'] == 'task_revision_applied' and revision == data.get('task_revision'):
            record.setdefault('applied_at', event['created_at'])
        elif event['type'] == 'input_superseded':
            record['replaced_by'] = data.get('replacement_revision')
        elif event['type'] == 'generation_replaced':
            record['completed_tools'] = len(data.get('completed_tool_ids', ()))
    history = []
    for message in messages:
        if 'blocks' not in message:
            continue
        task, *results = message['blocks']
        record = evidence.get(task['revision'], {})
        status = task['queue_status'] or 'accepted'
        if record.get('replaced_by'):
            status = 'superseded'
        elif record.get('applied_at'):
            status = 'applied'
        proposal = json.loads(message['proposal'])
        text = '\n'.join(proposal[k] for k in ('shared_prefix', 'fragment', 'shared_suffix') if proposal.get(k))
        history.append(dict(receipt=message['id'], revision=task['revision'], submitted_at=message['created_at'],
                            source_session_id=message['session_id'],
                            text=text, status=status, artifacts=results,
                            mode=proposal.get('edit_mode'), replace_current=message['replacement'], **record))
    return dict(version=1, session_id=owner, task_id=task_id, requirements=history,
                edit_base=edit_base(db, owner, task_id))


def edit_base(db, owner, task_id):
    # 必须在当前会话有回执；水位同时覆盖其他已关联总会话的在途要求。
    links = json.dumps(work_identity.linked_receipts(db, owner, task_id))
    row = db.execute(f"""SELECT t.status,
            (SELECT reason FROM runtime_attempts WHERE task_id=t.id ORDER BY id DESC LIMIT 1) AS reason,
            {SessionInputs.DESIRED_SQL} AS revision,
            max(m.id) AS receipt, g.updated_at AS permission_at
        FROM runtime_tasks t JOIN runtime_permissions g ON g.task_id=t.id
        JOIN main_work_tasks l ON l.task=t.id JOIN main_conversation_messages m ON m.id=l.receipt
        WHERE t.id=? AND m.session_id=? AND t.mode='interactive'
          AND ({work_identity.OWN_TASK_SQL} OR m.id IN (SELECT value FROM json_each(?)))
          AND NOT t.session_archived AND t.session_deleted_at IS NULL
          AND (g.state='declared' OR (g.state='authorized' AND julianday(g.expires_at)>julianday('now')))
          AND EXISTS (SELECT 1 FROM main_work_tasks a JOIN main_conversation_messages r ON r.id=a.receipt
            LEFT JOIN work_receipt_queue w ON w.receipt=a.receipt
            LEFT JOIN runtime_input_queue q ON q.id=w.queue_id AND q.task_id=t.id
            WHERE a.task=t.id AND (r.session_id=m.session_id OR r.id IN (SELECT value FROM json_each(?)))
              AND coalesce(a.input_id,q.runtime_message_id)=(
                SELECT json_extract(detail,'$.input_id') FROM runtime_events
                WHERE task_id=t.id AND type='user_message' ORDER BY id DESC LIMIT 1))
          AND NOT EXISTS (SELECT 1 FROM runtime_input_queue q WHERE q.task_id=t.id AND q.status='queued'
            AND NOT EXISTS (SELECT 1 FROM work_receipt_queue w JOIN main_conversation_messages r ON r.id=w.receipt
                WHERE w.queue_id=q.id AND (r.session_id=m.session_id OR r.id IN (SELECT value FROM json_each(?)))))
        GROUP BY t.id""", (task_id, owner, links, links, links)).fetchone()
    if row and editable_status(row['status'], row['reason']):
        return {key:row[key] for key in row.keys() if key != 'reason'}
    return None


def validate_edit(db, owner, task_id, expected):
    if edit_base(db, owner, task_id) != expected:
        raise StateConflict('任务状态、权限或要求已变化，未提交。请刷新后核对修改。')


def attach_choices(db, messages):
    """选择按钮只指向原回执的有效候选；点击仍须由 WorkChoice 重验快照。"""
    pending = {m['id']: m for m in messages if m['source'] == 'reply' and 'blocks' not in m}
    if not pending or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='runtime_tasks'").fetchone():
        return
    rows = db.execute(f'''SELECT m.id,m.session_id,t.id AS task_id,t.status,t.updated_at,p.directory,
            coalesce(t.session_name,substr(t.goal,1,100)) AS title,c.expires_at,
            EXISTS (SELECT 1 FROM main_work_tasks l JOIN main_conversation_messages r ON r.id=l.receipt
                    WHERE l.task=t.id AND r.session_id=m.session_id AND {work_identity.OWN_TASK_SQL}) AS same_session
        FROM json_each(?) page JOIN main_conversation_messages m ON m.id=page.value
        JOIN work_dispatch_operations o ON o.receipt=m.id AND o.status='waiting'
        JOIN conversation_pending_context c ON c.context_id='work-choice:desktop:'||m.session_id||':'||m.id
            AND c.kind='choice' AND c.owner='desktop' AND c.conversation_id=m.session_id
            AND c.expected_revision=cast(m.id AS TEXT) AND c.status='active' AND c.expires_at>CURRENT_TIMESTAMP
        JOIN json_each(c.candidates,'$.items.tasks') item
        JOIN runtime_tasks t ON t.id=item.key AND t.session_deleted_at IS NULL AND NOT t.session_archived
        JOIN runtime_project_sessions p ON p.task_id=t.id
        JOIN runtime_permissions g ON g.task_id=t.id AND (g.state='declared' OR
            (g.state='authorized' AND julianday(g.expires_at)>julianday('now')))
        WHERE NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='material_scope_reset')
        ''', (json.dumps(list(pending)),))
    for row in rows:
        link = work_identity.local_tasks(db, row['session_id'], task=row['task_id']).get(row['task_id'])
        if not row['same_session'] and not link:
            continue
        message = pending[row['id']]
        if 'blocks' not in message:
            message.update(blocks_version=1, space='main', session_id=row['session_id'],
                           blocks=[dict(type='task_choice', receipt=row['id'], expires_at=row['expires_at'], items=[])])
        message['blocks'][0]['items'].append(dict(task_id=row['task_id'],
            title=(link or {}).get('display_title') or row['title'],
            project=Path(row['directory']).name, status=row['status'], updated_at=row['updated_at']))


def attach_lookups(db, messages, notice_failure=None):
    """只为本地查询回执展示当时的结果。操作预览、旧文本与已变更材料不推测关联。"""
    pending = {m['id']: m for m in messages if m['source'] == 'reply' and 'blocks' not in m}
    if not pending or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='runtime_tasks'").fetchone():
        return
    rows = db.execute("""SELECT m.id,m.session_id,item.value,
            EXISTS (SELECT 1 FROM runtime_permissions p WHERE p.task_id=t.id AND (p.state='declared'
                OR (p.state='authorized' AND julianday(p.expires_at)>julianday('now')))) AS accessible,
            CASE WHEN json_extract(item.value,'$.failure_reason_text') IS NULL
                 AND json_extract(item.value,'$.status')=t.status
                 AND json_extract(c.candidates,'$.items.tasks.'||t.id)=t.updated_at
                 THEN (SELECT reason FROM runtime_attempts WHERE task_id=t.id ORDER BY id DESC LIMIT 1)
            END AS legacy_reason
        FROM json_each(?) page JOIN main_conversation_messages m ON m.id=page.value
        JOIN conversation_pending_context c ON c.context_id='work:local:'||m.session_id||':'||m.id
          AND c.owner='local' AND c.conversation_id=m.session_id AND c.expected_revision=cast(m.id AS TEXT)
        JOIN json_each(c.candidates,'$.items.views') item
        JOIN runtime_tasks t ON t.id=json_extract(item.value,'$.task_id')
        WHERE m.role='assistant' AND c.kind='approval' AND json_valid(c.candidates)
          AND json_extract(c.candidates,'$.items.action') IN ('inspect','summarize')
          AND t.session_deleted_at IS NULL AND NOT t.session_archived
          AND EXISTS (SELECT 1 FROM main_work_tasks l JOIN main_conversation_messages r ON r.id=l.receipt
                      WHERE r.session_id=m.session_id AND l.task=t.id AND r.id<m.id)
          AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='material_scope_reset'
                          AND julianday(e.created_at)>=julianday(m.created_at))
        ORDER BY m.id,item.key""", (json.dumps(list(pending)),))
    for row in rows:
        message = pending[row['id']]
        if 'blocks' not in message:
            message.update(blocks_version=1, space='main', session_id=row['session_id'],
                           blocks=[dict(type='task_lookup', items=[])])
        item = json.loads(row['value'])
        if not row['accessible']:
            item.pop('failure_reason_text', None)
        elif notice_failure and row['legacy_reason']:
            # 旧查询仅在任务时间戳和状态均未变化时补充原因，绝不套用后续重试的错误。
            if reason := notice_failure(item['status'], row['legacy_reason']):
                item['failure_reason_text'] = reason
        message['blocks'][0]['items'].append(item)


def attach_confirmations(db, messages):
    """只有原会话的正式操作预览可选；不从模型文字推断操作或目标。"""
    pending = {m['id']: m for m in messages if m['source'] == 'reply' and 'blocks' not in m}
    if not pending or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='runtime_tasks'").fetchone():
        return
    rows = db.execute("""SELECT m.id,m.session_id,c.expires_at,c.status,
            json_extract(c.candidates,'$.items.action') AS action,
            json_extract(c.candidates,'$.items.confirmation') AS metadata,
            t.id AS task_id, c.expires_at>CURRENT_TIMESTAMP AS live
        FROM json_each(?) page JOIN main_conversation_messages m ON m.id=page.value
        JOIN main_conversation_sessions s ON s.id=m.session_id AND NOT s.archived AND NOT s.work_thread
        JOIN conversation_pending_context c ON c.context_id='work:local:'||m.session_id||':'||m.id
            AND c.kind='approval' AND c.owner='local' AND c.conversation_id=m.session_id
            AND c.expected_revision=cast(m.id AS TEXT) AND json_valid(c.candidates)
        JOIN json_each(c.candidates,'$.items.tasks') item
        LEFT JOIN runtime_tasks t ON t.id=item.key AND NOT t.session_archived AND t.session_deleted_at IS NULL
            AND (item.value=t.updated_at OR item.value=t.updated_at||':'||t.work_display
                 OR (json_extract(c.candidates,'$.items.action')='deny_tool'
                     AND instr(item.value,t.updated_at||':')=1))
            AND EXISTS (SELECT 1 FROM runtime_permissions p WHERE p.task_id=t.id AND (p.state='declared'
                        OR (p.state='authorized' AND julianday(p.expires_at)>julianday('now'))))
            AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='material_scope_reset'
                            AND julianday(e.created_at)>=julianday(m.created_at))
        WHERE m.role='assistant' AND m.source='reply' AND json_type(c.candidates,'$.items.confirmation')='object'
            AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions WHERE session_id=s.id)
        ORDER BY m.id,item.id""", (json.dumps(list(pending)),))
    for row in rows:
        message = pending[row['id']]
        if 'blocks' not in message:
            meta = json.loads(row['metadata'])
            # 预览一旦被替换就不再提供操作。只有原样匹配时才省去手输确认指令。
            if sha256(message['content'].encode()).hexdigest() != meta['digest']:
                continue
            state = 'expired' if row['status'] == 'active' and not row['live'] else row['status']
            message.update(blocks_version=1, space='main', session_id=row['session_id'], blocks=[dict(
                type='task_confirmation', receipt=row['id'], action=row['action'], label=meta['label'],
                preview=message['content'][:-meta['footer_length']], state=state, expires_at=row['expires_at'], items=[])])
        block = message['blocks'][0]
        if block['state'] == 'active' and row['task_id'] is not None:
            block['items'].append(row['task_id'])

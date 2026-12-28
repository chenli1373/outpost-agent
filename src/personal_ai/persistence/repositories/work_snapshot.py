"""同一 SQLite 快照中的总会话任务索引。客户端只保存校验值，不改写业务状态。"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from . import deliveries, work_notices
from .session_inputs import SessionInputs
from .usage_view import task_usage
from .work_presentation import WORK_TITLE_SQL


def _index(db, owner):
    return db.execute(f'''WITH owned AS (
        SELECT l.task, max(m.id) AS latest_receipt FROM main_conversation_messages m
        JOIN main_work_tasks l ON l.receipt=m.id
        WHERE m.session_id=? AND m.role='assistant' GROUP BY l.task)
        SELECT t.id,t.status,t.created_at,t.updated_at,t.applied_revision,t.result_revision,t.input_revision,
            {SessionInputs.DESIRED_SQL} AS desired_revision,t.execution_priority,t.work_display,
            owned.latest_receipt,d.first_receipt,d.origin, p.directory,
            {WORK_TITLE_SQL} AS title,
            json_extract(o.proposal,'$.goal_summary') AS summary,
            (SELECT max(id) FROM runtime_events WHERE task_id=t.id) AS event_id,
            (SELECT max(updated_at) FROM runtime_task_steps WHERE task_id=t.id) AS step_at,
            (SELECT max(id) FROM runtime_tool_calls WHERE task_id=t.id) AS last_tool,
            (SELECT max(finished_at) FROM runtime_tool_calls WHERE task_id=t.id) AS tool_at,
            (SELECT max(id) FROM runtime_model_calls WHERE task_id=t.id) AS last_call,
            (SELECT max(finished_at) FROM runtime_model_calls WHERE task_id=t.id) AS call_at,
            (SELECT max(id) FROM runtime_artifacts WHERE task_id=t.id) AS artifact_watermark,
            (SELECT max(coalesce(finished_at,started_at)) FROM runtime_delivery_attempts WHERE task_id=t.id) AS delivery_at,
            (SELECT max(id) FROM runtime_attempts WHERE task_id=t.id) AS attempt_id,
            g.updated_at AS grant_at,CASE WHEN g.state='authorized' AND
                coalesce(julianday(g.expires_at),0)<=julianday('now') THEN 'expired' ELSE g.state END AS permission_state
        FROM owned JOIN runtime_tasks t ON t.id=owned.task
        LEFT JOIN runtime_permissions g ON g.task_id=t.id
        LEFT JOIN runtime_project_sessions p ON p.task_id=t.id
        LEFT JOIN work_dispatch_sequences d ON d.task=t.id AND d.owner=?
        LEFT JOIN work_dispatch_operations o ON o.receipt=d.first_receipt AND o.status='accepted'
            AND json_valid(o.proposal) AND NOT EXISTS (SELECT 1 FROM runtime_events e
                WHERE e.task_id=t.id AND e.type='material_scope_reset')
        WHERE t.session_deleted_at IS NULL AND NOT t.session_archived
        ORDER BY t.updated_at DESC,t.id DESC''', (owner, owner))


def revision_artifacts(db, task, revision):
    # 文件快照沿工具调用回溯输入；不要按文件名或任务最新版本猜测归属。
    rows = db.execute('''SELECT a.id,a.kind,a.version,a.status,a.created_at,f.path,
            json_extract(e.detail,'$.task_revision') AS revision
        FROM runtime_artifacts a
        LEFT JOIN runtime_file_snapshots f ON f.artifact_id=a.id
        LEFT JOIN runtime_script_snapshots b ON b.artifact_id=a.id
        LEFT JOIN runtime_tool_calls c ON c.id=coalesce(f.tool_record_id,b.tool_record_id)
            AND c.task_id=a.task_id AND c.session_id=a.session_id AND c.status='ok'
        LEFT JOIN runtime_model_calls m ON m.id=c.model_call_id AND m.task_id=a.task_id
        JOIN runtime_events e ON e.task_id=a.task_id AND e.session_id=a.session_id AND
            ((a.kind='runtime_response' AND e.type='artifact_written' AND json_extract(e.detail,'$.artifact_id')=a.id)
             OR (e.id=m.input_event_id AND e.type='user_message'))
        WHERE a.task_id=? AND a.status IN ('ready','accepted') AND json_extract(e.detail,'$.task_revision')=?
            AND e.id>coalesce((SELECT max(id) FROM runtime_events WHERE task_id=? AND type='material_scope_reset'),0)
        ORDER BY a.id DESC''', (task, revision, task))
    results = {}
    for row in rows:
        item = dict(row)
        path = item.pop('path')
        if path:
            item['name'] = Path(path).name
        results.setdefault(path or row['id'], item)
    return list(results.values())


def result_evidence(db, task, artifacts):
    """仅在已核实的当前要求版本内区分归档和正式验收。"""
    if not artifacts:
        return ''
    notes = []
    files = [a['id'] for a in artifacts if a.get('name')]
    if files:
        states = deliveries.archive_states(db, [task])
        saved = sum(states.get((task, key), (None,))[0] in ('saved', 'separate') for key in files)
        notes.append('文件已归档' if saved == len(files) else f'已核实归档 {saved}/{len(files)} 份文件')
    accepted = {row[0] for row in db.execute("""SELECT a.id FROM runtime_events e JOIN runtime_artifacts a
        ON a.id=json_extract(e.detail,'$.artifact_id') AND a.task_id=e.task_id AND a.session_id=e.session_id
        WHERE e.task_id=? AND e.type='artifact_accepted'""", (task,))}
    # 同一要求可能重跑过，旧回复通过不代表新回复已验收。
    response = next((a['id'] for a in artifacts if a['kind']=='runtime_response'), None)
    if response in accepted:
        notes.append('本版回复有正式验收记录')
    if count := len(accepted.intersection(files)):
        notes.append(f'{count} 份文件有正式验收记录')
    if response not in accepted and not accepted.intersection(files):
        notes.append('未查到本版正式验收记录')
    return ' · '.join(notes)


def _card(db, row):
    item = {key:row[key] for key in ('id', 'status', 'created_at', 'updated_at', 'latest_receipt', 'first_receipt',
            'origin', 'permission_state', 'input_revision', 'desired_revision', 'applied_revision', 'result_revision',
            'work_display', 'execution_priority', 'attempt_id')}
    if row['permission_state'] not in ('declared', 'authorized'):
        return dict(item, restricted=True)
    task = row['id']
    item.update(title=row['title'], summary=row['summary'], project=Path(row['directory']).name if row['directory'] else None)
    steps = db.execute('''SELECT step_key,title,status FROM runtime_task_steps
        WHERE task_id=? AND attempt_id=? AND status!='superseded' ORDER BY step_order,id''',
        (task, row['attempt_id'])).fetchall()
    item['steps'] = [dict(step) for step in steps]
    if row['status'] == 'blocked':
        item['authorization_rejected'] = bool(db.execute('''SELECT 1 FROM runtime_events e
            JOIN runtime_sessions s ON s.id=e.session_id AND s.task_id=e.task_id
            WHERE e.task_id=? AND s.attempt_id=? AND e.type='initial_authorization_rejected'
            AND e.id>(SELECT coalesce(max(id),0) FROM runtime_events WHERE task_id=e.task_id AND type='user_message')
            LIMIT 1''', (task,row['attempt_id'])).fetchone())
    tools = db.execute('''SELECT count(*) AS calls FROM runtime_tool_calls WHERE task_id=?
        AND status NOT IN ('proposed','denied')''', (task,)).fetchone()
    item['tool_calls'] = tools['calls']
    usage = task_usage(db, task)
    item['usage'] = usage['total']
    if clock := usage['timeline']:
        item['timing'] = {key:value for key,value in clock.items() if key != 'segments'}
    item['artifacts'] = revision_artifacts(db, task, row['result_revision']) if row['result_revision'] else []
    return item


def snapshot(db, owner, known, runtime):
    rows = list(_index(db, owner))
    visible = {r['id'] for r in rows}
    changed = []
    for row in rows:
        deps = runtime.dependencies.status(row['id'], db=db) or {}
        # 版本含权限、入队和上下游变化，不能只比较任务更新时间。
        revision = sha256(json.dumps([tuple(row), deps], sort_keys=True).encode()).hexdigest()
        if known.get(str(row['id'])) == revision:
            continue
        item = _card(db, row)
        if item.get('timing', {}).get('phase') == 'queued':
            item['wait_reason'] = runtime.execution_wait_reason(row['id'], db=db)
        if row['status'] == 'blocked' and row['permission_state'] == 'declared':
            item['initial_authorization'] = runtime.initial_authorization_binding(db, owner, row['id'])
        if deps and not item.get('restricted'):
            item['dependency_status'] = deps['dependency_status']
            item['depends_on'] = [r['task_id'] for r in deps['depends_on'] if r['task_id'] in visible]
        changed.append(dict(item, revision=revision))
    return dict(version=1, session_id=owner, as_of=datetime.now(timezone.utc).isoformat(),
                order=[r['id'] for r in rows], changed=changed, notices=work_notices.page(db))

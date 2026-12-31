"""Version the existing worker step ledger from accepted input and frozen evidence.

Steps describe obligations, not a second executor. Independent files share the
same prerequisites. Only the normal delivery check may satisfy a file step.
"""
from collections import defaultdict, deque
import json


def bind(runtime, db, task, session, detail, now):
    attempt = db.execute('SELECT attempt_id FROM runtime_sessions WHERE task_id=? AND id=?',
                         (task, session)).fetchone()[0]
    revision = str(detail['task_revision'])
    previous = db.execute('''SELECT step_key, input_version, status, artifact_id, checkpoint, failure_category FROM runtime_task_steps
        WHERE task_id=? AND attempt_id=? AND (step_key IN ('prepare','execute','persist','deliver')
        OR step_key GLOB 'output:*') ORDER BY step_order''', (task, attempt)).fetchall()
    continuing = any(row['status'] == 'running' and row['step_key'] != 'deliver' for row in previous)
    if previous:
        # Preserve the exact previous checkpoint before replacing the live projection.
        runtime._event(db, task, session, 'work_plan_replaced', {
            'steps': [dict(row) for row in previous], 'revision': detail['task_revision']})
        db.execute("DELETE FROM runtime_task_steps WHERE task_id=? AND attempt_id=? AND step_key GLOB 'output:*'",
                   (task, attempt))
    slots = detail.get('outputs') or (['*'] if detail.get('requires_file') else [])
    deps = runtime.dependencies.status(task, db=db)
    prepare = '核对前置成果' if deps else '准备输入和权限'
    definitions = [('prepare', prepare, [])]
    for i, slot in enumerate(slots, 1):
        title = f'生成文件 {i}' if slot == '*' else f'生成 {slot}'
        definitions.append((f'output:{i}', title, ['prepare']))
    definitions.extend([('execute', '核对交付内容' if slots else '执行任务',
                         [key for key, _, _ in definitions[1:]] or ['prepare']),
                        ('persist', '保存结果', ['execute']), ('deliver', '交付结果', ['persist'])])
    for order, (key, title, needs) in enumerate(definitions, 1):
        checkpoint = json.dumps({'input_id': detail['input_id'], 'depends_on': needs})
        db.execute('''INSERT INTO runtime_task_steps(task_id,attempt_id,step_key,step_order,title,input_version,
                checkpoint,updated_at) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(task_id,attempt_id,step_key) DO UPDATE SET step_order=excluded.step_order,
                input_version=excluded.input_version,title=excluded.title,checkpoint=excluded.checkpoint,
                status='pending',started_at=NULL,finished_at=NULL,artifact_id=NULL,data_version=NULL,
                failure_category=NULL,failure_detail=NULL,next_action=NULL,retry_count=0,updated_at=excluded.updated_at''',
            (task, attempt, key, order, title, revision, checkpoint, now))
    runtime._event(db, task, session, 'work_plan_bound', {
        'revision': detail['task_revision'], 'input_id': detail['input_id'], 'attempt_id': attempt,
        'outputs': slots, 'prerequisites': len(deps['depends_on']) if deps else 0})
    if 'delivery_boundary' in detail:
        refresh(runtime, db, task, session, now, detail=detail)
    if continuing:
        advance(db, task, session, now, starting=True)


def _current(db, task, session):
    return db.execute('''SELECT p.id,p.step_key,p.artifact_id,p.status FROM runtime_task_steps p
        JOIN runtime_sessions s ON s.attempt_id=p.attempt_id AND s.task_id=p.task_id
        JOIN runtime_tasks t ON t.id=p.task_id AND p.input_version=cast(t.input_revision as text)
        JOIN runtime_messages m ON m.id=json_extract(CASE WHEN json_valid(p.checkpoint) THEN p.checkpoint END,'$.input_id')
            AND m.session_id=s.id AND m.role='user'
        WHERE s.id=? AND p.task_id=? AND (p.step_key IN ('prepare','execute') OR p.step_key GLOB 'output:*')
        ORDER BY p.step_order''', (session, task)).fetchall()


def _outputs(db, task, session):
    return [r for r in _current(db, task, session) if r['step_key'].startswith('output:') and r['status'] != 'superseded']


def refresh(runtime, db, task, session, now, *, detail=None, check=None):
    rows = _outputs(db, task, session)
    if not rows:
        return
    detail = detail or runtime.latest_input_detail(session, db=db)
    check = check or runtime.delivery_check(task, session, db=db)
    matches = defaultdict(deque)
    for label, artifact in check.matched:
        matches[label].append(artifact)
    changes = []
    for row in rows:
        index = int(row['step_key'].split(':')[1]) - 1
        slot = (detail.get('outputs') or ['*'])[index]
        artifact = matches[slot].popleft() if matches[slot] else None
        state = 'completed' if artifact else 'pending'
        if artifact == row['artifact_id']:
            continue
        reused = bool(artifact and artifact <= detail['through_artifact'])
        db.execute('''UPDATE runtime_task_steps SET status=?,artifact_id=?,data_version=?,finished_at=?,updated_at=?
            WHERE id=?''', (state, artifact, 'retained' if reused else 'current' if artifact else None,
                            now if artifact else None, now, row['id']))
        changes.append(dict(step_key=row['step_key'], artifact_id=artifact, reused=reused))
    if changes:
        advance(db, task, session, now)
        runtime._event(db, task, session, 'work_plan_progress', {
            'revision': detail['task_revision'], 'changes': changes})


def notice(db, task, session):
    # Never promote filenames or text from a proposal to system instructions.
    rows = _outputs(db, task, session)
    if not rows:
        return ''
    ready = sum(row['status'] == 'completed' for row in rows)
    return (f'本次文件计划：已核验 {ready}/{len(rows)} 项。按用户要求核对内容与工具回执，'
            '保留已满足要求的文件，只处理缺失或需修改项。不得因数量足够而忽略内容要求。')


def advance(db, task, session, now, *, starting=False):
    """Move the visible cursor; execution order is free among independent outputs."""
    rows = _current(db, task, session)
    if not rows or rows[0]['step_key'] != 'prepare':
        return False
    if starting:
        db.execute("""UPDATE runtime_task_steps SET status='completed',finished_at=?,updated_at=?,
                   failure_category=NULL,failure_detail=NULL,next_action=NULL WHERE id=?""", (now, now, rows[0]['id']))
    elif rows[0]['status'] != 'completed':
        return False
    pending = [row for row in rows[1:] if row['status'] not in ('completed', 'superseded')]
    for i, row in enumerate(pending):
        if row['status'] == 'running' and i:
            db.execute("UPDATE runtime_task_steps SET status='pending',updated_at=? WHERE id=?", (now, row['id']))
        elif not i and row['status'] != 'running' and (starting or row['status'] == 'pending'):
            db.execute("""UPDATE runtime_task_steps SET status='running',updated_at=?,started_at=coalesce(started_at,?),
                retry_count=retry_count+(status IN ('failed','blocked')),finished_at=NULL,
                failure_category=NULL,failure_detail=NULL,next_action=NULL WHERE id=?""", (now, now, row['id']))
    return True

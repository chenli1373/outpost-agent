"""用现有计划和执行事件恢复跟进基线，不另建任务或运行队列。"""

import json

from ..database import StateConflict


def current_plan(db, task_id):
    row = db.execute("""SELECT id,detail FROM runtime_events WHERE task_id=?
        AND type IN ('project_schedule_saved','project_schedule_cancelled') ORDER BY id DESC LIMIT 1""",
                     (task_id,)).fetchone()
    if not row:
        return None, None
    return row['id'], json.loads(row['detail']).get('watch_files')


def last_success(store, task_id, revision):
    # 只认该检查之后的第一次结束，避免把用户后来发起的成功轮次算成检查成功。
    with store.session() as db:
        row = db.execute("""SELECT w.detail FROM runtime_events w
            WHERE w.task_id=? AND w.id>? AND w.type='project_watch_started'
            AND (SELECT json_extract(f.detail,'$.status') FROM runtime_events f
                 WHERE f.task_id=w.task_id AND f.session_id=w.session_id
                 AND f.id>w.id AND f.type='session_finished' ORDER BY f.id LIMIT 1)='completed'
            ORDER BY w.id DESC LIMIT 1""", (task_id, revision)).fetchone()
        return json.loads(row[0])['evidence'] if row else None


def project_statuses(store, task_id):
    with store.session() as db:
        rows = db.execute("""SELECT t.id,t.status,s.id AS session_id,
            (SELECT max(a.id) FROM runtime_artifacts a WHERE a.task_id=t.id) AS artifact_id
            FROM runtime_project_sessions p JOIN runtime_tasks t ON t.id=p.task_id
            JOIN runtime_sessions s ON s.id=(SELECT id FROM runtime_sessions WHERE task_id=t.id
                AND role='executor' ORDER BY attempt DESC,id DESC LIMIT 1)
            WHERE p.directory=(SELECT directory FROM runtime_project_sessions WHERE task_id=?)
            AND t.id!=? AND t.session_deleted_at IS NULL AND t.session_archived=0
            AND NOT EXISTS (SELECT 1 FROM runtime_project_schedules q WHERE q.task_id=t.id AND q.remaining>0)
            ORDER BY t.id DESC LIMIT 20""", (task_id, task_id))
        return [dict(row) for row in rows]


def update_block(runtime, db, task_id, reason):
    latest = db.execute("""SELECT type,detail FROM runtime_events WHERE task_id=? AND type IN
        ('project_watch_blocked','project_watch_cleared','project_schedule_saved','project_schedule_cancelled')
        ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
    previous = json.loads(latest['detail'])['reason'] if latest and latest['type'] == 'project_watch_blocked' else None
    if previous != reason:
        runtime._event(db, task_id, None, 'project_watch_blocked' if reason else 'project_watch_cleared',
                       {'reason': reason})


def active_blocks(store):
    with store.session() as db:
        return [dict(row) for row in db.execute("""SELECT t.id AS task_id,e.id AS event_id,
            json_extract(e.detail,'$.reason') AS reason FROM runtime_project_schedules q
            JOIN runtime_tasks t ON t.id=q.task_id JOIN runtime_events e ON e.id=(
                SELECT id FROM runtime_events WHERE task_id=t.id AND type IN
                ('project_watch_blocked','project_watch_cleared','project_schedule_saved','project_schedule_cancelled')
                ORDER BY id DESC LIMIT 1)
            WHERE e.type='project_watch_blocked' AND t.session_deleted_at IS NULL AND t.session_archived=0
            ORDER BY e.id""")]


def finish_watch(runtime, db, task_id, session_id, detail):
    if detail['status'] != 'completed':
        return
    row = db.execute("""SELECT type,detail FROM runtime_events WHERE task_id=? AND session_id=?
        AND type IN ('project_watch_started','session_finished') ORDER BY id DESC LIMIT 1""",
                     (task_id, session_id)).fetchone()
    if not row or row['type'] != 'project_watch_started':
        return
    detail['watch'] = True
    started = json.loads(row['detail'])
    if started.get('changes') and current_plan(db, task_id)[0] == started['revision']:
        runtime._event(db, task_id, session_id, 'project_watch_changed', {'changes': started['changes']})


def claim_notices(runtime):
    """前台与桌面共用同一消费记录，重启或切换入口不会重发。"""
    with runtime.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        notices = []
        rows = db.execute("""SELECT t.id AS task_id,e.id,e.type FROM runtime_project_schedules q
            JOIN runtime_tasks t ON t.id=q.task_id JOIN runtime_events e ON e.id=(
                SELECT id FROM runtime_events WHERE task_id=t.id AND type IN
                ('project_watch_blocked','project_watch_changed','project_watch_cleared',
                 'project_schedule_saved','project_schedule_cancelled','project_watch_notified')
                ORDER BY id DESC LIMIT 1)
            WHERE e.type IN ('project_watch_blocked','project_watch_changed')
            AND t.session_archived=0 AND t.session_deleted_at IS NULL AND t.notify_completion=1""").fetchall()
        for row in rows:
            runtime._event(db, row['task_id'], None, 'project_watch_notified', {'event_id': row['id']})
            notices.append({'task_id': row['task_id'], 'status': row['type']})
        return notices


def record_probe(runtime, db, task_id, session_id, plan, now, evidence, changes):
    if current_plan(db, task_id)[0] != plan['revision'] or not db.execute(
            'SELECT 1 FROM runtime_tasks WHERE id=? AND session_deleted_at IS NULL AND session_archived=0',
            (task_id,)).fetchone():
        raise StateConflict('计划已经变更')
    # append_followup 已在同一事务领取第一期。离线期间其余到期窗口合并入本轮。
    extra = min(plan['remaining'] - 1, int((now - plan['due_at']) // plan['interval_seconds']))
    if extra:
        db.execute('''UPDATE runtime_project_schedules SET remaining=remaining-?,
            due_at=due_at+interval_seconds*? WHERE task_id=?''', (extra, extra, task_id))
    update_block(runtime, db, task_id, None)
    runtime._event(db, task_id, session_id, 'project_watch_started',
                        {'due_at': plan['due_at'], 'count': extra + 1, 'evidence': evidence,
                         'revision': plan['revision'], 'changes': changes})

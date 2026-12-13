"""用现有计划和执行事件恢复跟进基线，不另建任务或运行队列。"""

from hashlib import sha256
import json
import re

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


def project_statuses(store, task_id, *, directory=None):
    with store.session() as db:
        rows = db.execute("""SELECT t.id,t.status,s.id AS session_id,
            (SELECT max(a.id) FROM runtime_artifacts a WHERE a.task_id=t.id) AS artifact_id
            FROM runtime_project_sessions p JOIN runtime_tasks t ON t.id=p.task_id
            JOIN runtime_sessions s ON s.id=(SELECT id FROM runtime_sessions WHERE task_id=t.id
                AND role='executor' ORDER BY attempt DESC,id DESC LIMIT 1)
            WHERE p.directory=coalesce(?,(SELECT directory FROM runtime_project_sessions WHERE task_id=?))
            AND t.id!=? AND t.session_deleted_at IS NULL AND t.session_archived=0
            AND NOT EXISTS (SELECT 1 FROM runtime_project_schedules q WHERE q.task_id=t.id AND q.remaining>0)
            AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='project_watch_settings')
            ORDER BY t.id DESC LIMIT 20""", (directory, task_id, task_id))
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


def offer_watch(runtime, db, task_id, session_id):
    """只处理被明确路由为一次性项目进度的会话。同一事项最多建议一次。"""
    project = db.execute("""SELECT directory FROM runtime_project_sessions p WHERE task_id=?
        AND EXISTS(SELECT 1 FROM runtime_events WHERE task_id=p.task_id AND type='project_progress_started')""",
        (task_id,)).fetchone()
    if not project:
        return
    message = db.execute("""SELECT coalesce(input_text,content) FROM runtime_messages WHERE session_id=?
        AND role='user' ORDER BY id DESC LIMIT 1""", (session_id,)).fetchone()
    if not message or len(message[0]) > 180 or not re.search('进度|进展|验收|跟进', message[0]):
        return
    subject = re.sub(r'帮我|麻烦|请|一下|看看|看下|查查|当前目录|这个项目|项目|进度|进展|怎么样|如何|跟进|最近|现在|的|[\s，。？！?！]', '', message[0])
    key = sha256(subject.casefold().encode()).hexdigest()
    previous = db.execute("""SELECT e.type FROM runtime_events e JOIN runtime_project_sessions p USING(task_id)
        WHERE p.directory=? AND e.type IN ('progress_asked','watch_suggested')
        AND json_extract(e.detail,'$.key')=? ORDER BY e.id DESC LIMIT 1""", (project[0], key)).fetchone()
    if not previous:
        runtime._event(db, task_id, session_id, 'progress_asked', {'key': key})
    elif previous[0] == 'progress_asked' and not db.execute("""SELECT 1 FROM runtime_project_schedules q
            JOIN runtime_project_sessions p USING(task_id) WHERE p.directory=? AND q.remaining>0""", (project[0],)).fetchone():
        runtime._event(db, task_id, session_id, 'watch_suggested', {'key': key})


def finish_watch(runtime, db, task_id, session_id, detail):
    if detail['status'] != 'completed':
        return
    row = db.execute("""SELECT type,detail FROM runtime_events WHERE task_id=? AND session_id=?
        AND type IN ('project_watch_started','session_finished') ORDER BY id DESC LIMIT 1""",
                     (task_id, session_id)).fetchone()
    if not row or row['type'] != 'project_watch_started':
        offer_watch(runtime, db, task_id, session_id)
        return
    detail['watch'] = True
    started = json.loads(row['detail'])
    revision = started['revision']
    if current_plan(db, task_id)[0] != revision:
        return
    config = settings(db, task_id, revision)
    changes = started.get('changes', [])
    if config:
        if config.get('paused') or config['version'] != started.get('settings_version'):
            return
        answer = db.execute("SELECT content FROM runtime_messages WHERE session_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
                            (session_id,)).fetchone()
        label = answer[0].strip().splitlines()[0][:100] if answer and answer[0].strip() else ''
        if config.get('closing') or (started['evidence'].get('closed_by') and label.startswith('【结案简报】')):
            db.execute('UPDATE runtime_project_schedules SET remaining=0 WHERE task_id=?', (task_id,))
            label = '已结案'
        elif started.get('baseline') or config['alert'] == 'silent':
            return
        elif config['alert'] == 'blocked':
            changes = [item for item in changes if item['status'] in {'blocked','failed','awaiting_user'}]
            if not changes and not label.startswith('【需要处理】'):
                return
        elif not changes and not label.startswith(('【重要变化】', '【需要处理】')):
            return
        prior = db.execute("""SELECT json_extract(detail,'$.summary') FROM runtime_events
            WHERE task_id=? AND id>? AND type='project_watch_changed' ORDER BY id DESC LIMIT 1""",
            (task_id, revision)).fetchone()
        if not changes and prior and label == prior[0]:
            return
        runtime._event(db, task_id, session_id, 'project_watch_changed',
                       {'changes': changes, 'summary': label, 'topic': config['topic']})
    elif changes:
        runtime._event(db, task_id, session_id, 'project_watch_changed', {'changes': changes})


def claim_notices(runtime, *, foreground=False):
    """前台与桌面共用同一消费记录，重启或切换入口不会重发。"""
    with runtime.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        notices = []
        if foreground:
            suggestion = db.execute("""SELECT e.id,e.task_id,p.directory FROM runtime_events e
                JOIN runtime_project_sessions p USING(task_id) JOIN runtime_tasks t ON t.id=e.task_id
                WHERE e.type='watch_suggested' AND t.session_deleted_at IS NULL AND t.session_archived=0
                AND NOT EXISTS(SELECT 1 FROM runtime_events n WHERE n.task_id=e.task_id
                    AND n.type='watch_suggestion_seen' AND n.id>e.id)
                AND NOT EXISTS(SELECT 1 FROM runtime_project_schedules q JOIN runtime_project_sessions w USING(task_id)
                    WHERE w.directory=p.directory) ORDER BY e.id DESC LIMIT 1""").fetchone()
            if suggestion:
                runtime._event(db, suggestion['task_id'], None, 'watch_suggestion_seen', {})
                notices.append(dict(suggestion) | {'status': 'watch_suggested'})
        rows = db.execute("""SELECT t.id AS task_id,e.id,e.type,e.detail FROM runtime_project_schedules q
            JOIN runtime_tasks t ON t.id=q.task_id JOIN runtime_events e ON e.id=(
                SELECT id FROM runtime_events WHERE task_id=t.id AND type IN
                ('project_watch_blocked','project_watch_changed','project_watch_cleared',
                 'project_schedule_saved','project_schedule_cancelled','project_watch_notified')
                ORDER BY id DESC LIMIT 1)
            WHERE e.type IN ('project_watch_blocked','project_watch_changed')
            AND t.session_archived=0 AND t.session_deleted_at IS NULL AND t.notify_completion=1""").fetchall()
        for row in rows:
            runtime._event(db, row['task_id'], None, 'project_watch_notified', {'event_id': row['id']})
            detail = json.loads(row['detail'])
            notice = {'task_id': row['task_id'], 'status': row['type']}
            if detail.get('topic'):
                notice.update(topic=detail['topic'], summary=detail['summary'])
            notices.append(notice)
        return notices


def record_probe(runtime, db, task_id, session_id, plan, now, evidence, changes):
    if current_plan(db, task_id)[0] != plan['revision'] or not db.execute(
            'SELECT 1 FROM runtime_tasks WHERE id=? AND session_deleted_at IS NULL AND session_archived=0',
            (task_id,)).fetchone():
        raise StateConflict('计划已经变更')
    config = plan.get('settings')
    if config != settings(db, task_id, plan['revision']):
        raise StateConflict('跟进设置已变更')
    # append_followup 已在同一事务领取第一期。离线期间其余到期窗口合并入本轮。
    count_checks = not config or config.get('count_checks', True)
    extra = int((now - plan['due_at']) // plan['interval_seconds'])
    if count_checks:
        extra = min(plan['remaining'] - 1, extra)
    if extra:
        db.execute('''UPDATE runtime_project_schedules SET remaining=remaining-?,
            due_at=due_at+interval_seconds*? WHERE task_id=?''', (extra if count_checks else 0, extra, task_id))
    update_block(runtime, db, task_id, None)
    runtime._event(db, task_id, session_id, 'project_watch_started',
                        {'due_at': plan['due_at'], 'count': extra + 1, 'evidence': evidence,
                         'revision': plan['revision'], 'settings_version': config and config['version'], 'changes': changes})


def settings(db, task_id, revision):
    row = db.execute("""SELECT id,detail FROM runtime_events WHERE task_id=? AND id>?
        AND type='project_watch_settings' ORDER BY id DESC LIMIT 1""", (task_id, revision)).fetchone()
    return (json.loads(row['detail']) | {'version': row['id']}) if row else None


def watches(runtime):
    reasons = {'material_unavailable': '找不到材料或无法读取，请核对文件和权限。',
               'confirmation_or_configuration': '请检查项目授权或模型设置。',
               'session_not_ready': '请打开简报会话，处理未完成的任务或检查模型额度。'}
    blocked = {r['task_id']: reasons.get(r['reason'], '本次未能核实进度。') for r in active_blocks(runtime.store)}
    with runtime.store.session() as db:
        db.execute('BEGIN')
        plans = []
        for row in db.execute('''SELECT q.*,p.directory,t.status,
                (SELECT id FROM runtime_sessions WHERE task_id=t.id AND role='executor' ORDER BY id DESC LIMIT 1) AS session_id
                FROM runtime_project_schedules q JOIN runtime_project_sessions p USING(task_id)
                JOIN runtime_tasks t ON t.id=p.task_id WHERE t.session_deleted_at IS NULL AND t.session_archived=0
                ORDER BY q.task_id DESC'''):
            revision, files = current_plan(db, row['task_id'])
            config = settings(db, row['task_id'], revision) if files is not None else None
            if config:
                check = db.execute("""SELECT type, created_at, json_extract(detail, '$.reason') AS reason,
                        json_extract(detail, '$.count') AS count FROM runtime_events
                    WHERE task_id=? AND id>? AND type IN ('project_schedule_skipped','project_watch_started')
                    ORDER BY id DESC LIMIT 1""", (row['task_id'], revision)).fetchone()
                plans.append(dict(row) | config | {'watch_files': files, 'reason': blocked.get(row['task_id']),
                                                   'last_check': dict(check) if check else None})
        return plans


def control(runtime, task_id, version, action, now, *, interval=None, correction=None, alert=None):
    with runtime.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        revision, files = current_plan(db, task_id)
        config = settings(db, task_id, revision) if files is not None else None
        row = db.execute('''SELECT q.* FROM runtime_project_schedules q JOIN runtime_tasks t ON t.id=q.task_id
            WHERE task_id=? AND t.session_deleted_at IS NULL AND t.session_archived=0''', (task_id,)).fetchone()
        if not row or not config or config.pop('version') != version:
            raise StateConflict('跟进安排已经变了，请重新查看。')
        if action == 'cancel':
            db.execute('DELETE FROM runtime_project_schedules WHERE task_id=?', (task_id,))
            runtime._event(db, task_id, None, 'project_schedule_cancelled', {})
            return
        remaining, due, seconds = row['remaining'], row['due_at'], row['interval_seconds']
        if action == 'pause' and remaining:
            config['paused'] = remaining
            remaining = 0
        elif action == 'resume' and config.get('paused'):
            remaining = config.pop('paused')
            due = now
        elif action == 'interval' and interval:
            seconds, due = interval, now + interval
        elif action == 'correct' and correction:
            config['correction'] = correction
            due = now
        elif action == 'alerts' and alert:
            config['alert'] = alert
        elif action == 'close' and remaining:
            config['closing'] = True
            due = now
        else:
            raise StateConflict('当前跟进状态不支持这项操作，请先查看跟进。')
        db.execute('UPDATE runtime_project_schedules SET remaining=?,due_at=?,interval_seconds=? WHERE task_id=?',
                   (remaining, due, seconds, task_id))
        runtime._event(db, task_id, None, 'project_watch_settings', config)
        if action == 'pause':
            runtime._event(db, task_id, None, 'project_watch_cleared', {})

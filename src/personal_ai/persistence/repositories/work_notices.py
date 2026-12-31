"""给已提交的 work_notice 增加定位和阅读状态；不复制正文、产物或权限。"""
import json

from ..database import StateConflict
from .work_outcome import failure_detail
from .work_presentation import WORK_TITLE_SQL


def delivery_mode(db):
    row = db.execute('SELECT mode FROM work_notification_preferences WHERE id=1').fetchone()
    return row[0] if row else 'system'


def set_delivery_mode(db, mode):
    db.execute("""INSERT INTO work_notification_preferences(id,mode) VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET mode=excluded.mode""", (mode,))


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS work_notification_preferences (
        id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL CHECK(mode IN ('system','quiet','off')))""")
    db.execute('''CREATE TABLE IF NOT EXISTS work_notice_state (
        message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
        receipt INTEGER NOT NULL REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
        task INTEGER NOT NULL, outcome INTEGER NOT NULL, artifact INTEGER,
        read_at TEXT, opened_at TEXT, UNIQUE(receipt,outcome)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS work_presentations (
        notice INTEGER PRIMARY KEY REFERENCES work_notice_state(message) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK(state IN ('pending','ready','fallback','card')),
        reply TEXT, CHECK ((state='ready')=(reply IS NOT NULL))
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS work_notice_task ON work_notice_state(task,outcome)')


def record(db, message, receipt, task, outcome, artifact):
    # 只有正式的终态事件才提供可跳转通知，旧纯文字保持原样。
    if outcome is not None:
        db.execute('''INSERT INTO work_notice_state(message,receipt,task,outcome,artifact)
            SELECT ?,?,?,e.id,? FROM runtime_events e WHERE e.id=? AND e.task_id=? AND e.type='session_finished' ''',
            (message, receipt, task, artifact, outcome, task))


_VISIBLE = '''FROM work_notice_state n JOIN main_conversation_messages m ON m.id=n.message
    JOIN main_conversation_sessions s ON s.id=m.session_id AND s.archived=0 AND s.work_thread=0
    JOIN main_conversation_messages r ON r.id=n.receipt AND r.session_id=s.id
    JOIN main_work_tasks l ON l.receipt=n.receipt AND l.task=n.task
    JOIN runtime_events e ON e.id=n.outcome AND e.task_id=n.task AND e.type='session_finished'
    JOIN runtime_tasks t ON t.id=n.task AND t.session_deleted_at IS NULL AND t.session_archived=0
'''
_FILTER = '''    WHERE m.source='work_notice' AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions WHERE session_id=s.id)'''
_DETAILS = '''    LEFT JOIN runtime_permissions p ON p.task_id=t.id
    LEFT JOIN runtime_artifacts a ON a.task_id=t.id AND a.id=n.artifact AND a.status IN ('ready','accepted')
    LEFT JOIN runtime_delivery_attempts d ON d.id=(
        SELECT max(a.id) FROM runtime_delivery_attempts a
        WHERE a.task_id=t.id AND a.artifact_id=n.artifact AND a.channel='desktop'
        AND (a.idempotency_key='desktop:'||t.id||':'||e.id
             OR a.idempotency_key GLOB 'desktop:'||t.id||':'||e.id||':[0-9]*'))
    LEFT JOIN work_dispatch_sequences seq ON seq.owner=s.id AND seq.task=t.id
    LEFT JOIN work_dispatch_operations o ON o.receipt=seq.first_receipt AND o.status='accepted' AND json_valid(o.proposal)
        AND NOT EXISTS (SELECT 1 FROM runtime_events x WHERE x.task_id=t.id AND x.type='material_scope_reset')
'''

_ACCESS = '''(p.state='declared' OR (p.state='authorized' AND
    julianday(p.expires_at)>julianday('now')))
    AND NOT EXISTS (SELECT 1 FROM runtime_events x WHERE x.task_id=t.id AND x.type='material_scope_reset' AND x.id>e.id)'''


def attach_failures(db, rows, describe):
    """按会话当前页回填原因，不依赖全局通知分页，也不把原因写回历史或模型上下文。"""
    notices = {row['id']: row for row in rows if row['source'] == 'work_notice'}
    if not notices:
        return
    query = """SELECT n.message, n.task, n.outcome, json_extract(e.detail,'$.status'), json_extract(e.detail,'$.reason')
        """ + _VISIBLE + _DETAILS + _FILTER + ' AND ' + _ACCESS + ' AND n.message IN (SELECT value FROM json_each(?))'
    for message, task, outcome, status, reason in db.execute(query, (json.dumps(list(notices)),)):
        if text := describe(status, reason):
            text = failure_detail(db, task, status, reason, outcome=outcome, fallback=text) or text
            notices[message]['content'] = f'任务 #{task} 未完成。失败原因：{text}'


def page(db, *, before=None, limit=40):
    counts = {row[0]:row[1] for row in db.execute('SELECT s.id,count(*) '+_VISIBLE+_FILTER+
        ' AND n.read_at IS NULL GROUP BY s.id')}
    rows = db.execute('''SELECT n.message AS id, s.id AS session_id, n.receipt, n.task AS task_id,
        n.outcome, m.created_at,n.read_at,n.opened_at,d.status AS desktop_delivery,
        json_extract(e.detail,'$.reason') AS outcome_reason, json_extract(e.detail,'$.status') AS status, '''+_ACCESS+f''' AS accessible,
        a.id AS artifact_id,a.version,{WORK_TITLE_SQL} AS title
        '''+_VISIBLE+_DETAILS+_FILTER+''' AND n.message<? ORDER BY n.message DESC LIMIT ?''', (before or 2**63-1,limit+1)).fetchall()
    items = []
    for row in rows[:limit]:
        item = dict(row)
        if not item['accessible']:
            item.update(title=None, artifact_id=None, version=None, outcome_reason=None)
        items.append(item)
    return dict(items=items, unread=sum(counts.values()), by_session=counts,
                next_before=items[-1]['id'] if len(rows)>limit else None)


def mark(db, owner, through, *, single, artifact=None):
    # 只更新本次看到的水位以内；新到达的消息不能被旧“全部已读”吞掉。
    condition = ' AND s.id=? AND n.message' + ('=?' if single else '<=?')
    params = [owner, through]
    if artifact is not None:
        condition += ' AND a.id=? AND '+_ACCESS
        params.append(artifact)
    rows = db.execute('SELECT n.message '+_VISIBLE+_DETAILS+_FILTER+condition, params).fetchall()
    if not any(row[0] == through for row in rows):
        raise StateConflict('通知或成果已变化，请刷新后重试。')
    db.executemany('''UPDATE work_notice_state SET read_at=coalesce(read_at,CURRENT_TIMESTAMP),
        opened_at=CASE WHEN ? THEN coalesce(opened_at,CURRENT_TIMESTAMP) ELSE opened_at END
        WHERE message=?''', [(artifact is not None,row[0]) for row in rows])



def mark_all(db, through):
    """将当前可见通知在指定全局水位内标记为已读。

    通知 ID 是跨会话单调递增的消息 ID，因此用全局水位而不是逐会话循环，
    可以保持原子性，并且不会把水位之后新到达的通知误标为已读。
    """
    rows = db.execute('SELECT n.message '+_VISIBLE+_FILTER+
        ' AND n.message<=? ORDER BY n.message', (through,)).fetchall()
    if not any(row[0] == through for row in rows):
        raise StateConflict('通知或成果已变化，请刷新后重试。')
    db.executemany("""UPDATE work_notice_state SET read_at=coalesce(read_at,CURRENT_TIMESTAMP)
        WHERE message=?""", [(row[0],) for row in rows])

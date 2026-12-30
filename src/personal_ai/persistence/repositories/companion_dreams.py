"""陪伴整理只引用已授权的用户发言，不持久化模型生成的私人摘要。"""
from datetime import datetime, timedelta

from ...domain.proactivity import mentions_blocked_topic, topic_key
from ...personalization.privacy import contains_credential
from ...personalization.retirement import SourceFilter, revision
from ..database import StateConflict
from . import companion_access, opportunities, work_dreams


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS companion_reflection (
        owner INTEGER PRIMARY KEY REFERENCES proactive_chat_sessions(session_id) ON DELETE CASCADE,
        identity TEXT NOT NULL, through INTEGER NOT NULL, status TEXT NOT NULL,
        last_attempt REAL NOT NULL DEFAULT 0)''')


def configure(db, owner, identity, through, enabled, now):
    if enabled:
        db.execute("""INSERT INTO companion_reflection(owner,identity,through,status) VALUES(?,?,?,'idle')
            ON CONFLICT(owner) DO UPDATE SET identity=excluded.identity,through=excluded.through,status='idle'""",
            (owner, identity, through))
    else:
        db.execute('DELETE FROM companion_reflection WHERE owner=?', (owner,))
        opportunities.cancel_binding(db, owner, now)
    db.execute("UPDATE proactive_opportunities SET status='cancelled',reason='control' WHERE source_message=?",
               (through,))


_SCOPE = """SELECT d.*,s.companion_revision,s.last_user_at FROM companion_reflection d
    JOIN proactive_chat_state s ON s.proactive_session_id=d.owner
    JOIN proactive_chat_sessions c ON c.session_id=d.owner AND c.status='active'
    WHERE s.enabled=1 AND s.paused=0 AND s.daily_limit>0 AND NOT EXISTS
    (SELECT 1 FROM main_learning_exclusions WHERE owner=d.owner)"""


def _materials(records, db, owner, after, now):
    rows = db.execute("""SELECT m.id,m.created_at,m.content FROM main_conversation_messages m
        WHERE m.session_id=? AND m.role='user' AND m.id>? ORDER BY m.id DESC LIMIT 12""",
        (owner, after)).fetchall()
    if not rows:
        return [], []
    active = db.execute("""SELECT o.id,m.content,m.id AS source_message,o.revision FROM proactive_opportunities o
        JOIN main_conversation_messages m ON m.id=o.source_message AND m.session_id=o.binding
        WHERE o.scope='companion' AND o.binding=? AND o.source_message<=? AND o.status IN ('pending','deferred')
        AND o.expires>? ORDER BY o.priority DESC,o.id DESC LIMIT 8""", (owner, after, now.timestamp())).fetchall()
    policy = SourceFilter.load(db)
    topics = records.active_proactive_topic_blocks(db)['topics']

    lookups = companion_access.lookup_messages(db, {row['id'] for row in rows} | {row['source_message'] for row in active})

    def safe(mid, text):
        return (mid not in lookups and 0 < len(text) <= 800 and not contains_credential(text) and not mentions_blocked_topic(text, topics)
                and policy.project(mid, text) == text and not records.is_companion_control(text, now))

    return ([dict(row) for row in reversed(rows) if safe(row['id'], row['content'])],
            [dict(id=row['id'], content=row['content']) for row in active
             if safe(row['source_message'], row['content']) and opportunities.signature(row['content']) == row['revision']])


def next_batch(records):
    now = records.clock()
    with records.store.session() as db:
        db.execute('BEGIN')
        row = db.execute(_SCOPE + " AND d.status!='running'").fetchone()
        if not row or not row['last_user_at'] or now.timestamp() - row['last_attempt'] < 900:
            return
        if now - datetime.fromisoformat(row['last_user_at']) < timedelta(minutes=10) or records._quiet(db, now):
            return
        newest = db.execute("SELECT max(id) FROM main_conversation_messages WHERE session_id=? AND role='user'",
                            (row['owner'],)).fetchone()[0]
        if not newest or newest <= row['through']:
            return
        budget = work_dreams.background_budget(db)
        if not budget['remaining']:
            return
        messages, active = _materials(records, db, row['owner'], row['through'], now)
        if messages:
            return dict(row, scope='companion', newest=newest, messages=messages, active=active,
                        sources=revision(db), quota=(0, budget['bucket'], budget['limit']))


def valid(records, db, job):
    row = db.execute(_SCOPE + ' AND d.owner=?', (job['owner'],)).fetchone()
    if not row or row['identity'] != job['identity'] or row['companion_revision'] != job['companion_revision']:
        return False
    return revision(db) == job['sources'] and _materials(records, db, job['owner'], job['through'], records.clock()) == (
        job['messages'], job['active'])


def claim(records, db, job):
    quota = work_dreams.background_budget(db)
    if not quota['remaining'] or job['quota'] != (0, quota['bucket'], quota['limit']) or not valid(records, db, job):
        raise StateConflict('陪伴整理的来源或额度已变化')
    # 领取和计费同事务推进游标；崩溃或结果不确定时不重放已经派发的批次。
    if not db.execute("""UPDATE companion_reflection SET through=?,status='running',last_attempt=?
        WHERE owner=? AND through=? AND status!='running'""",
        (job['newest'], records.clock().timestamp(), job['owner'], job['through'])).rowcount:
        raise StateConflict('陪伴整理已领取')


def settle(db, job, status):
    return db.execute("""UPDATE companion_reflection SET status=? WHERE owner=? AND identity=? AND through=?
        AND status='running'""", (status, job['owner'], job['identity'], job['newest'])).rowcount


def apply(records, db, job, result):
    now = records.clock()
    sources = {m['id']: m['content'] for m in job['messages']}
    active = {m['id'] for m in job['active']}
    if (not set(result.close) <= active or not {idea.source for idea in result.ideas} <= sources.keys()
            or not valid(records, db, job) or not settle(db, job, 'done')):
        raise StateConflict('陪伴整理的证据已失效')
    for number in result.close:
        db.execute("""UPDATE proactive_opportunities SET status='cancelled',reason='resolved',updated=?
            WHERE id=? AND binding=? AND scope='companion' AND status IN ('pending','deferred')""",
            (now.timestamp(), number, job['owner']))
    selected = set()
    for idea in result.ideas:
        text = sources[idea.source]
        # 主题必须有用户原话依据；只存去重键，实际回访重新核对来源。
        if not idea.topic.strip() or idea.topic not in text or idea.source in selected:
            continue
        selected.add(idea.source)
        start = now + timedelta(hours=idea.after_hours)
        opportunities.offer(db, scope='companion', binding=job['owner'], key=f'turn:{idea.source}',
            revision=opportunities.signature(text), kind=idea.kind, now=now, available=start,
            expires=start+timedelta(days=idea.window_days), source=idea.source,
            priority=3 if idea.kind == 'experience' else 2, confidence=0.8,
            cooldown=opportunities.signature('revisit:' + topic_key(idea.topic)))
    # 一次即时发言先成为待判断项；整理后无可接续内容（包括取消本身）就撤下，
    # 否则同一次取消会同时关闭旧经历并派生新的回访。
    db.executemany("""UPDATE proactive_opportunities SET status='cancelled',reason='no_follow_up',updated=?
        WHERE scope='companion' AND binding=? AND source_message=? AND status='pending' AND priority=1""",
        ((now.timestamp(), job['owner'], mid) for mid in sources.keys() - selected))

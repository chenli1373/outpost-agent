"""主动机会：与消息、生成共用事务；只引用来源，不另存聊天内容。"""
from datetime import timedelta
from hashlib import sha256

from ...domain.proactivity import mentions_blocked_topic
from ...personalization.retirement import SourceFilter
from ..database import StateConflict


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS proactive_opportunities (
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL CHECK(scope IN ('main','companion')),
        binding INTEGER NOT NULL REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
        event_key TEXT NOT NULL, kind TEXT NOT NULL, revision TEXT NOT NULL,
        source_message INTEGER REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
        available REAL NOT NULL, expires REAL NOT NULL, next_check REAL NOT NULL,
        priority INTEGER NOT NULL, confidence REAL NOT NULL, cooldown_key TEXT,
        status TEXT NOT NULL CHECK(status IN ('pending','claimed','deferred','sent','skipped','expired','cancelled')),
        generation INTEGER UNIQUE REFERENCES main_conversation_generations(id) ON DELETE SET NULL,
        message INTEGER REFERENCES main_conversation_messages(id) ON DELETE SET NULL,
        reason TEXT, feedback TEXT, updated REAL NOT NULL,
        UNIQUE(scope,binding,event_key,revision), CHECK(available<expires))''')
    db.execute('''CREATE INDEX IF NOT EXISTS proactive_due
        ON proactive_opportunities(scope,binding,status,next_check)''')
    db.execute('''CREATE INDEX IF NOT EXISTS proactive_origin ON proactive_opportunities(source_message)''')


def offer(db, *, scope, binding, key, revision, kind, now, available, expires,
          source=None, priority=0, confidence=1.0, cooldown=None):
    """相同事件只提升尚未决定的候选；迟到批次不能重开已消费、撤回或延期的机会。"""
    stamp = now.timestamp()
    if expires <= now or available >= expires:
        return
    db.execute('''INSERT INTO proactive_opportunities(scope,binding,event_key,revision,kind,available,
        expires,next_check,source_message,priority,confidence,cooldown_key,status,updated)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)
        ON CONFLICT(scope,binding,event_key,revision) DO UPDATE SET kind=excluded.kind,
        available=excluded.available,next_check=excluded.next_check,expires=excluded.expires,
        priority=excluded.priority,confidence=excluded.confidence,cooldown_key=excluded.cooldown_key,
        updated=excluded.updated WHERE status='pending' AND priority<excluded.priority''',
        (scope, binding, key, revision, kind, available.timestamp(), expires.timestamp(),
         available.timestamp(), source, priority, confidence, cooldown, stamp))


def signature(text):
    return sha256(text.encode()).hexdigest()


def user_turn(db, owner, message, content, now):
    # 新发言结束前一轮的即时接续，已整理的未来经历另按其实际窗口判断。
    db.execute("""UPDATE proactive_opportunities SET status='cancelled',reason='new_turn',updated=?
        WHERE scope='companion' AND binding=? AND kind IN ('conversation','casual')
        AND status IN ('pending','deferred') AND source_message IS NOT ?
        AND NOT EXISTS (SELECT 1 FROM companion_reflection r WHERE r.owner=binding AND source_message>r.through)
        """, (now.timestamp(), owner, message))
    if content.strip():
        offer(db, scope='companion', binding=owner, key=f'turn:{message}', revision=signature(content),
              kind='conversation', now=now, available=now, expires=now+timedelta(days=2),
              source=message, priority=1, confidence=0.5)


def cancel_binding(db, owner, now):
    db.execute("""UPDATE proactive_opportunities SET status='cancelled',reason='binding_changed',updated=?
        WHERE scope='companion' AND binding=? AND status IN ('pending','deferred','claimed')""",
        (now.timestamp(), owner))


def _permitted(db, item, topics, visibility):
    if item['source_message'] is None:
        return item['kind'] == 'casual'
    row = db.execute("""SELECT id,content FROM main_conversation_messages
        WHERE id=? AND session_id=? AND role='user'""", (item['source_message'], item['binding'])).fetchone()
    return (row is not None and signature(row['content']) == item['revision']
            and visibility.project(row['id'], row['content']) == row['content']
            and not mentions_blocked_topic(row['content'], topics))


def select(db, owner, now, topics, slot):
    stamp = now.timestamp()
    db.execute("""UPDATE proactive_opportunities SET status='expired',reason='window_closed',updated=?
        WHERE scope='companion' AND binding=? AND status IN ('pending','deferred') AND expires<=?""",
        (stamp, owner, stamp))
    visibility = SourceFilter.load(db)
    rows = db.execute("""SELECT * FROM proactive_opportunities WHERE scope='companion' AND binding=?
        AND status IN ('pending','deferred') AND next_check<=? AND available<=?
        ORDER BY priority DESC,confidence DESC,expires,id LIMIT 16""", (owner, stamp, stamp)).fetchall()
    for row in rows:
        if _permitted(db, row, topics, visibility):
            return row['id']
        db.execute("UPDATE proactive_opportunities SET status='cancelled',reason='restricted',updated=? WHERE id=?",
                   (stamp, row['id']))
    # 到期时钟是独立的自然交流机会，无需用户先输入。相同时间槽只评估一次。
    key = f'clock:{slot}'
    offer(db, scope='companion', binding=owner, key=key, revision='1', kind='casual', now=now,
          available=now, expires=now+timedelta(hours=2))
    row = db.execute("""SELECT id FROM proactive_opportunities WHERE scope='companion'
        AND binding=? AND event_key=? AND status='pending'""", (owner, key)).fetchone()
    return row['id'] if row else None


def claim(db, item, generation, now):
    if db.execute("""UPDATE proactive_opportunities SET status='claimed',generation=?,updated=?
            WHERE id=? AND status IN ('pending','deferred')""", (generation, now.timestamp(), item)).rowcount != 1:
        raise StateConflict('主动机会已被处理')


def current(db, generation, owner, now, topics):
    row = db.execute("""SELECT * FROM proactive_opportunities WHERE scope='companion' AND binding=?
        AND generation=? AND status='claimed' AND expires>?""", (owner, generation, now.timestamp())).fetchone()
    if not row or not _permitted(db, row, topics, SourceFilter.load(db)):
        raise StateConflict('主动机会已过期或来源变化')
    return row


def finish(db, generation, now, *, status, reason, message=None, review=None):
    db.execute("""UPDATE proactive_opportunities SET status=?,reason=?,updated=?,message=?,
        next_check=coalesce(?,next_check) WHERE generation=? AND status='claimed'""",
        (status, reason, now.timestamp(), message, review.timestamp() if review else None, generation))

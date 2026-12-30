"""主动机会：与消息、生成共用事务；只引用来源，不另存聊天内容。"""
from datetime import datetime, timedelta
from hashlib import sha256

from ...domain.public_lookup import lookup_turn
from ...domain.proactivity import asks_proactive_reason, mentions_blocked_topic, topic_key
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


def upgrade_decisions(db):
    """机会可反复评估；每次生成只记录自己的关联、原因和复核时间，不复制来源正文。"""
    columns = {r[1] for r in db.execute('PRAGMA table_info(main_conversation_generations)')}
    if 'opportunity_id' in columns:
        return
    db.execute('''ALTER TABLE main_conversation_generations ADD COLUMN opportunity_id INTEGER
        REFERENCES proactive_opportunities(id) ON DELETE SET NULL''')
    db.execute('ALTER TABLE main_conversation_generations ADD COLUMN decision_reason TEXT')
    db.execute('ALTER TABLE main_conversation_generations ADD COLUMN review_at REAL')
    # 旧库只能证明当前关联；已被后续评估覆盖的回合保持未知，不按时间猜测。
    db.execute("""UPDATE main_conversation_generations AS g SET opportunity_id=o.id,
        decision_reason=CASE WHEN g.status=o.status OR (g.status='completed' AND o.status='sent') THEN o.reason END,
        review_at=CASE WHEN g.status='deferred' AND o.status='deferred' THEN o.next_check END
        FROM proactive_opportunities AS o WHERE o.generation=g.id AND o.scope='companion'
        AND g.source='proactive' AND g.proactive_session_id=o.binding""")
    db.execute('CREATE INDEX proactive_generation_opportunity ON main_conversation_generations(opportunity_id)')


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
        WHERE id=? AND session_id=? AND role='user'
          AND NOT EXISTS (SELECT 1 FROM main_conversation_web_reads WHERE message=main_conversation_messages.id)
        """, (item['source_message'], item['binding'])).fetchone()
    return (row is not None and signature(row['content']) == item['revision']
            and visibility.project(row['id'], row['content']) == row['content']
            and not lookup_turn(row['content']) and not asks_proactive_reason(row['content'])
            and not mentions_blocked_topic(row['content'], topics))


def explain_last_send(db, owner, before, topics):
    """先锁定最近一条主动消息；证据不完整时不能退到更早一次发送。"""
    unknown = '没有足够的记录核实这次主动聊天的原因。'
    message = db.execute("""SELECT id,content,created_at FROM main_conversation_messages
        WHERE session_id=? AND id<? AND role='assistant' AND source='proactive'
        ORDER BY id DESC LIMIT 1""", (owner, before)).fetchone()
    if not message:
        return '这段聊天里没有更早的主动消息可供核对。'
    item = db.execute("""SELECT o.* FROM proactive_opportunities o
        JOIN main_conversation_generations g ON g.id=o.generation AND g.opportunity_id=o.id
        AND g.proactive_session_id=o.binding AND g.message_id=o.message AND g.decision_reason=o.reason
        WHERE o.scope='companion' AND o.binding=? AND o.message=? AND o.status='sent'
        AND g.source='proactive' AND g.status='completed'""", (owner, message['id'])).fetchone()
    policy = SourceFilter.load(db)
    if (not item or policy.project(message['id'], message['content']) != message['content']
            or mentions_blocked_topic(message['content'], topics) or not _permitted(db, item, topics, policy)):
        return unknown
    sent = datetime.fromisoformat(message['created_at'])
    timing = {'casual': '到了预定的主动聊天时段', 'conversation': '有之前的聊天可以接着聊',
              'experience': '到了适合回访之前那件事的时间', 'interest': '有之前聊过的兴趣话题可以接续'}.get(item['kind'])
    purpose = {'casual': '我想找个轻松的话题，和你随便聊两句。',
               'interest': '我想聊点你可能感兴趣的事。',
               'follow_up': '我想问问之前聊的事有没有新进展。'}.get(item['reason'])
    return f'上次是 {sent:%m 月 %d 日 %H:%M}。当时{timing}，{purpose}' if timing and purpose else unknown


def select(db, owner, now, topics, slot):
    stamp = now.timestamp()
    db.execute("""UPDATE proactive_opportunities SET status='expired',reason='window_closed',updated=?
        WHERE scope='companion' AND binding=? AND status IN ('pending','deferred') AND expires<=?""",
        (stamp, owner, stamp))
    visibility = SourceFilter.load(db)
    rows = db.execute("""SELECT * FROM proactive_opportunities AS o WHERE o.scope='companion' AND o.binding=?
        AND o.status IN ('pending','deferred') AND o.next_check<=? AND o.available<=?
        -- 旧的即时接续在 Dreaming 尚未整理完时会暂时保留，以便整理能
        -- 把它转换为兴趣/经历机会；但不能在这段窗口里先发送旧接续。
        -- 只让最新一条 conversation/casual 候选进入选择，避免用户连续
        -- 发言时把已经过时的上一条消息重新提起。
        AND NOT (o.kind IN ('conversation','casual') AND o.source_message IS NOT NULL
            AND EXISTS (SELECT 1 FROM proactive_opportunities AS newer
                WHERE newer.scope=o.scope AND newer.binding=o.binding
                  AND newer.kind IN ('conversation','casual')
                  AND newer.status IN ('pending','deferred')
                  AND newer.source_message IS NOT NULL
                  AND newer.source_message>o.source_message))
        ORDER BY o.priority DESC,o.confidence DESC,o.expires,o.id LIMIT 16""", (owner, stamp, stamp)).fetchall()
    for row in rows:
        if _permitted(db, row, topics, visibility):
            if not recently_sent(db, owner, row['cooldown_key'], now):
                return row['id']
            db.execute("UPDATE proactive_opportunities SET status='skipped',reason='cooldown',updated=? WHERE id=?",
                       (stamp, row['id']))
            continue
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
    if db.execute("""UPDATE proactive_opportunities SET status='claimed',generation=?,reason=NULL,updated=?
            WHERE id=? AND status IN ('pending','deferred')""", (generation, now.timestamp(), item)).rowcount != 1:
        raise StateConflict('主动机会已被处理')


def current(db, generation, owner, now, topics):
    row = db.execute("""SELECT * FROM proactive_opportunities WHERE scope='companion' AND binding=?
        AND generation=? AND status='claimed' AND expires>?""", (owner, generation, now.timestamp())).fetchone()
    if not row or not _permitted(db, row, topics, SourceFilter.load(db)):
        raise StateConflict('主动机会已过期或来源变化')
    return row


def finish(db, generation, now, *, status, reason, message=None, review=None):
    review_at = review.timestamp() if review else None
    changed = db.execute("""UPDATE proactive_opportunities SET status=?,reason=?,updated=?,message=?,
        next_check=coalesce(?,next_check) WHERE generation=? AND status='claimed'""",
        (status, reason, now.timestamp(), message, review_at, generation)).rowcount
    if changed:
        db.execute("""UPDATE main_conversation_generations SET decision_reason=?,review_at=?
            WHERE id=? AND source='proactive'""", (reason, review_at, generation))


def mark_reply(db, owner, text, now, *, control=False):
    """只关联紧随其后的第一条用户发言，不将无关长答或简短礼貌回复升级为喜好。"""
    row = db.execute("""SELECT o.id,m.content FROM proactive_opportunities o
        JOIN main_conversation_messages m ON m.id=o.message AND m.session_id=o.binding
        WHERE o.scope='companion' AND o.binding=? AND o.status='sent' AND o.updated>=?
          AND (o.feedback IS NULL OR o.feedback='opened')
          AND m.id=(SELECT max(id) FROM main_conversation_messages WHERE session_id=?)""",
        (owner, now.timestamp()-86400, owner)).fetchone()
    if not row:
        return
    key = topic_key(text)
    reply_terms = set(zip(key, key[1:], key[2:]))
    prompt = topic_key(row['content'])
    overlap = reply_terms & set(zip(prompt, prompt[1:], prompt[2:]))
    feedback = 'brief' if len(key) <= 6 else 'continued' if len(overlap) >= 2 else 'answered'
    if control or any(term in key for term in ('不想聊', '别再问', '没兴趣', '不感兴趣', '不想再聊')):
        feedback = 'control' if control else 'declined'
    db.execute('UPDATE proactive_opportunities SET feedback=? WHERE id=?', (feedback, row['id']))


def pace(db, owner, now, *, feedback=True):
    """只用本会话最近的实际互动，慢下来不改变永久偏好和用户的配置。"""
    until = db.execute("SELECT value FROM settings WHERE key='companion_slower_until'").fetchone()
    if until and now.timestamp() < float(until[0]):
        return 2.0
    if not feedback:
        return 1.0
    rows = db.execute("""SELECT feedback,updated FROM proactive_opportunities
        WHERE scope='companion' AND binding=? AND status='sent' AND updated>=?
        ORDER BY updated DESC LIMIT 8""", (owner, now.timestamp()-28*86400)).fetchall()
    if not rows:
        return 1.0
    if rows[0]['feedback'] in (None, 'opened'):
        return 1.4 if len(rows) > 1 and rows[1]['feedback'] in (None, 'opened') else 1.05
    # 只有多个不同日期的独立接续才轻微偏向相应时段，仍不突破用户设定的硬门槛。
    days = {datetime.fromtimestamp(row['updated'], now.tzinfo).date() for row in rows
            if row['feedback'] == 'continued' and
            abs(datetime.fromtimestamp(row['updated'], now.tzinfo).hour-now.hour) <= 2}
    return 0.9 if len(days) >= 3 else 1.0


def recently_sent(db, owner, cooldown, now):
    return bool(cooldown and db.execute("""SELECT 1 FROM proactive_opportunities
        WHERE scope='companion' AND binding=? AND status='sent' AND cooldown_key=?
        AND updated>=? AND (feedback IS NULL OR feedback!='continued') LIMIT 1""",
        (owner, cooldown, now.timestamp()-3*86400)).fetchone())

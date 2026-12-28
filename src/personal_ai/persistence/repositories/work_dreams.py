"""按总会话和工作事项保存空闲整理进度。版本只是可丢弃的派生数据。"""
from datetime import datetime
from hashlib import sha256

import json
from uuid import uuid4

from ...personalization.privacy import ensure_memory_safe
from ..database import StateConflict
from . import work_items


SCHEMA = '''
CREATE TABLE IF NOT EXISTS main_learning_exclusions (
    owner INTEGER PRIMARY KEY REFERENCES main_conversation_sessions(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS main_dream_policy (
    owner INTEGER PRIMARY KEY REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
    identity TEXT NOT NULL, idle INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS main_dream_queue (
    owner INTEGER, number INTEGER, stamp TEXT NOT NULL, status TEXT NOT NULL,
    updated REAL NOT NULL, PRIMARY KEY(owner,number),
    FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS main_dream_versions (
    owner INTEGER, number INTEGER, version INTEGER, through INTEGER NOT NULL,
    facts TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(owner,number,version),
    FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS dream_source_removed AFTER DELETE ON main_work_sources BEGIN
    DELETE FROM main_dream_versions WHERE owner=OLD.owner;
    UPDATE main_dream_queue SET stamp=hex(randomblob(16)),status='pending' WHERE owner=OLD.owner;
END;
'''


def _safe(text):
    try:
        ensure_memory_safe('work_summary', text)
        return True
    except StateConflict:
        return False


def _version(row):
    facts = []
    for fact in json.loads(row['facts']):
        if not _safe(fact['text']):
            continue
        if fact.get('proposal') and not _safe(fact['proposal']['text']):
            del fact['proposal']
        facts.append(fact)
    return dict(row) | {'facts': facts}


def latest(db, owner, number):
    if not number:
        return None
    row = db.execute('''SELECT version,through,facts,created FROM main_dream_versions
        WHERE owner=? AND number=? ORDER BY version DESC LIMIT 1''', (owner, number)).fetchone()
    if row:
        return _version(row)


def history(records):
    with records.store.session() as db:
        db.execute('BEGIN')
        owner = records._current(db)
        number = work_items.focus(db, owner)
        rows = db.execute("""SELECT version,through,facts,created FROM main_dream_versions
            WHERE owner=? AND number=? ORDER BY version DESC LIMIT 2""", (owner, number)).fetchall()
    versions = [_version(row) for row in rows]
    current = versions[0] if versions else None
    previous = versions[1] if len(versions) == 2 else None
    # 每版最多 18 条，按原话顺序比较，包含用户选中的方案来源。
    old, new = (previous['facts'], current['facts']) if previous else ([], [])
    return {'current': current, 'previous': previous,
            'added': [fact for fact in new if fact not in old],
            'removed': [fact for fact in old if fact not in new]}


def touch(db, owner, number, *, invalidate=False):
    if invalidate:
        db.execute('DELETE FROM main_dream_versions WHERE owner=? AND number=?', (owner, number))
    if db.execute("SELECT 1 FROM main_dream_queue WHERE owner=? AND number=? AND status='uncertain'",
                  (owner, number)).fetchone():
        return
    db.execute('''INSERT OR REPLACE INTO main_dream_queue
        SELECT owner,?,?,'pending',unixepoch() FROM main_dream_policy WHERE owner=?''',
               (number, uuid4().hex, owner))


def excluded(db, owner):
    return bool(db.execute('SELECT 1 FROM main_learning_exclusions WHERE owner=?', (owner,)).fetchone())


def exclude(db, owner):
    # 已接续会话可以引用本会话的原话，需要同步清除它们的派生摘要。
    db.execute("""INSERT OR IGNORE INTO main_learning_exclusions(owner)
        SELECT ? UNION SELECT owner FROM main_work_sources WHERE origin=?""", (owner, owner))
    for table in ('main_dream_versions', 'main_dream_queue', 'main_dream_policy'):
        db.execute(f'DELETE FROM {table} WHERE owner IN (SELECT owner FROM main_learning_exclusions)')


def inherit(db, owner, source):
    if excluded(db, source):
        exclude(db, owner)
        return
    for table, fields in (('main_dream_policy', 'identity,idle'),
                          ('main_dream_versions', 'number,version,through,facts,created'),
                          ('work_practice_candidates', 'number,version,evidence'),
                          ('main_dream_queue', "number,hex(randomblob(16)),CASE WHEN status='running' THEN 'uncertain' ELSE status END,updated")):
        db.execute(f'INSERT INTO {table} SELECT ?,{fields} FROM {table} WHERE owner=?', (owner, source))


def activity(db, owner):
    """Count records for this owner only, independently of the twelve-row UI limit."""
    works = db.execute('SELECT count(*) FROM main_work_items WHERE owner=?', (owner,)).fetchone()[0]
    summarized = db.execute('SELECT count(DISTINCT number) FROM main_dream_versions WHERE owner=?',
                            (owner,)).fetchone()[0]
    states = dict(db.execute('SELECT status,count(*) FROM main_dream_queue WHERE owner=? GROUP BY status',
                             (owner,)))
    return dict(works=works, summarized=summarized, states=states)


def manage(records, action, model, identity, confirmation, idle=300):
    with records.store.session() as db:
        db.execute('BEGIN' if action == 'dream_status' else 'BEGIN IMMEDIATE')
        owner = records._current(db)
        token = sha256(f'{owner}:{identity}'.encode()).hexdigest()
        if action == 'dream_on':
            if confirmation != token:
                raise StateConflict('会话或模型已切换，请重新确认。')
            owner = records._active_session(db)
        if action == 'dream_private':
            owner = records._active_session(db)
            exclude(db, owner)
        source_private = bool(db.execute('''SELECT 1 FROM main_work_sources s
            JOIN main_learning_exclusions e ON e.owner=s.origin WHERE s.owner=?''', (owner,)).fetchone())
        if action == 'dream_resume':
            if confirmation != token:
                raise StateConflict('会话或模型已变化，请重新确认。')
            if source_private:
                raise StateConflict('接续来源仍禁止学习。请先打开原会话恢复学习，或开始空白对话。')
            db.execute('DELETE FROM main_learning_exclusions WHERE owner=?', (owner,))
        if action == 'dream_on' and excluded(db, owner):
            raise StateConflict('本段对话已禁止学习。请先说“恢复这段对话的学习”。')
        result = control(db, owner, work_items.focus(db, owner), action, identity, idle)
        return dict(result, activity=activity(db, owner), private=excluded(db, owner), source_private=source_private,
                    model=model, confirmation=token, budget=records.store.daily_budget(db))


def control(db, owner, number, action, identity, idle):
    policy = db.execute('SELECT * FROM main_dream_policy WHERE owner=?', (owner,)).fetchone()
    unchanged = action == 'dream_on' and bool(policy) and policy['identity'] == identity and policy['idle'] == idle
    if action == 'dream_on' and not unchanged:
        if policy and policy['identity'] != identity:
            db.execute('DELETE FROM main_dream_versions WHERE owner=?', (owner,))
        db.execute('INSERT OR REPLACE INTO main_dream_policy VALUES (?,?,?)', (owner, identity, idle))
        for row in db.execute('SELECT number FROM main_work_items WHERE owner=?', (owner,)):
            touch(db, owner, row[0])
    elif action == 'dream_off':
        db.execute('DELETE FROM main_dream_versions WHERE owner=?', (owner,))
        db.execute('DELETE FROM main_dream_policy WHERE owner=?', (owner,))
        db.execute('DELETE FROM main_dream_queue WHERE owner=?', (owner,))
    elif action == 'dream_retry':
        if not policy or identity != policy['identity'] or not number:
            raise StateConflict('请先选择工作并为当前模型开启空闲整理。')
        if db.execute("SELECT 1 FROM main_dream_queue WHERE owner=? AND number=? AND status='running'",
                      (owner, number)).fetchone():
            raise StateConflict('这项工作正在整理，请稍后说“查看整理状态”。')
        touch(db, owner, number)
        db.execute("UPDATE main_dream_queue SET status='requested',stamp=? WHERE owner=? AND number=?",
                   (uuid4().hex, owner, number))
    elif action == 'dream_undo':
        previous = latest(db, owner, number)
        if not previous:
            raise StateConflict('当前工作没有可回退的模型摘要。')
        db.execute('DELETE FROM main_dream_versions WHERE owner=? AND number=? AND version=?',
                   (owner, number, previous['version']))
        db.execute("UPDATE main_dream_queue SET status='paused', stamp=? WHERE owner=? AND number=?",
                   (uuid4().hex, owner, number))
    policy = db.execute('SELECT * FROM main_dream_policy WHERE owner=?', (owner,)).fetchone()
    rows = db.execute('''SELECT i.title,q.number,q.status FROM main_dream_queue q
        JOIN main_work_items i USING(owner,number) WHERE q.owner=? ORDER BY i.revision DESC LIMIT 12''', (owner,))
    queue = [dict(r) for r in rows]
    for item in queue:
        if item['status'] == 'suggestions':
            pending = {}
            if item['number'] == number:
                saved = {row[0] for row in db.execute('''SELECT evidence FROM work_practice_candidates
                    WHERE owner=? AND number=? AND version=(SELECT max(version) FROM main_dream_versions
                    WHERE owner=? AND number=?)''', (owner, number, owner, number))}
                # 旧版队列只保留提示，沿用实时核对。
                pending = {key: conflict for key, conflict in _candidates(db, owner, number).items()
                           if not saved or key in saved}
            if pending:
                item.update(candidate_count=len(pending), conflict_count=sum(pending.values()))
            else:
                item['status'] = 'done'
        if not _safe(item['title']):
            item['title'] = '工作 #' + str(item['number'])
    return {'unchanged': unchanged, 'enabled': bool(policy), 'matches': bool(policy and policy['identity'] == identity),
            'idle': policy['idle'] if policy else idle, 'queue': queue,
            'snapshot': latest(db, owner, number)}


# 空闲整理的授权独立于聊天记忆共享，不能复用可能含有个人记忆的助手原文。
_LINKED = """(json_array_length(r.memory_ids)>0 OR
    coalesce(json_array_length(r.diagnostics,'$.history_memory_ids'),0)>0)"""


def legacy_through(db):
    row = db.execute("SELECT value FROM settings WHERE key='legacy_recall_through'").fetchone()
    return int(row[0]) if row else 0


def _messages(db, owner, number, after):
    return db.execute(f'''WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
        SELECT m.id,CASE WHEN c.replacement IS NULL THEN m.role ELSE 'user' END role,
            (m.role='user' AND c.replacement IS NULL AND EXISTS (
                SELECT 1 FROM main_work_drafts draft
                JOIN main_conversation_messages reply ON reply.id=draft.message
                JOIN main_work_members member ON member.message=reply.id
                WHERE draft.message=(SELECT min(next.id) FROM main_conversation_messages next
                    WHERE next.session_id=m.session_id AND next.id>m.id)
                AND member.number=w.number
                AND reply.id<=s.through AND NOT EXISTS (SELECT 1 FROM main_work_changes changed
                    WHERE changed.owner=? AND changed.message=reply.id)
            )) AS drafted,
            coalesce(c.replacement,substr(m.content,coalesce(seg.start,0)+1)) AS text
        FROM main_work_members w JOIN main_conversation_messages m ON m.id=w.message
        JOIN scope s ON s.origin=m.session_id AND m.id<=s.through
        LEFT JOIN main_work_segments seg ON seg.message=m.id
        LEFT JOIN main_work_changes c ON c.owner=? AND c.message=m.id
        WHERE w.number=? AND m.id>?
        AND (m.role='user' OR m.id>? OR EXISTS (SELECT 1 FROM main_conversation_memory_recall WHERE message=m.id))
        AND NOT EXISTS (SELECT 1 FROM main_conversation_memory_recall r WHERE r.message=m.id AND {_LINKED})
        AND m.source IN ('user','reply') AND coalesce(c.replacement,'x')!=''
        ORDER BY m.id LIMIT 25''', (owner, owner, owner, owner, number, after, legacy_through(db)))


def _pages(db, owner, number, after):
    # The model batch limit applies to eligible messages, not skipped rows.
    while True:
        count = 0
        for row in _messages(db, owner, number, after):
            yield row
            count += 1
            after = row['id']
        if count < 25:
            return


def next_batch(records):
    with records.store.session() as db:
        owner = records._current(db)
        policy = db.execute('SELECT * FROM main_dream_policy WHERE owner=?', (owner,)).fetchone()
        if not policy or excluded(db, owner):
            return
        state = db.execute('SELECT activity_revision,activity_at FROM proactive_chat_state WHERE id=1').fetchone()
        now = records.clock().timestamp()
        last = datetime.fromisoformat(state['activity_at']).timestamp() if state['activity_at'] else 0
        cutoff = now - policy['idle']
        budget = records.store.daily_budget(db)
        if budget['used'] >= (budget['limit'] or 0):
            return
        row = db.execute('''SELECT q.*,i.state,i.title FROM main_dream_queue q JOIN main_work_items i USING(owner,number)
            WHERE q.owner=? AND (q.status='requested' OR (q.status='pending' AND q.updated<=? AND ?<=?))
            ORDER BY q.status='requested' DESC,i.state='当前' DESC,q.updated,i.revision DESC LIMIT 1''',
                         (owner, cutoff, last, cutoff)).fetchone()
        if not row:
            return
        previous = latest(db, owner, row['number'])
        if previous:
            # 老版本摘要中可能保存了带个人记忆的方案标题，保留用户自己的决定。
            for fact in previous['facts']:
                if proposal := fact.get('proposal'):
                    receipt = db.execute(f'SELECT {_LINKED} FROM main_conversation_memory_recall r WHERE r.message=?',
                                         (proposal['id'],)).fetchone()
                    restricted = bool(receipt[0]) if receipt else proposal['id'] <= legacy_through(db)
                    if restricted:
                        del fact['proposal']
        after = previous['through'] if previous else 0
        messages, size = [], 0
        skipped = False
        for message in _pages(db, owner, row['number'], after):
            if not _safe(message['text']):
                skipped = True
                continue
            size += len(message['text'])
            if size > 10000 or len(messages) >= 24:
                break
            messages.append(dict(message))
        else:
            message = None
        if not messages or (not message and not any(m['role']=='user' for m in messages)):
            db.execute('UPDATE main_dream_queue SET status=? WHERE stamp=?',
                       ('oversize' if message else 'sensitive' if skipped else 'done', row['stamp']))
            return
        # 用户对上批最后一条建议的简短确认需要保留建议原文。
        if after and messages[0]['role'] == 'user':
            prior = _messages(db, owner, row['number'], after-1).fetchone()
            if (prior and prior['id'] == after and prior['role'] == 'assistant'
                    and len(prior['text']) <= 2000 and _safe(prior['text'])):
                messages.insert(0, dict(prior))
        title = row['title'] if _safe(row['title']) else '当前工作'
        return dict(row) | {'title': title, 'identity': policy['identity'], 'activity': state['activity_revision'],
                            'messages': messages, 'previous': previous, 'more': message is not None}


def claim(db, job, stamp):
    # 与额度预留同事务。另一派发者即使已读取相同批次，也无法再次领取。
    check(db, job)
    db.execute("UPDATE main_dream_queue SET status='running',stamp=? WHERE stamp=?", (stamp, job['stamp']))


def check(db, job, *, dispatched=False):
    if not db.execute('''SELECT 1 FROM main_dream_queue q JOIN main_dream_policy p USING(owner)
        JOIN proactive_chat_state s ON s.session_id=q.owner AND s.id=1
        WHERE q.owner=? AND q.number=? AND q.stamp=? AND (q.status='running' AND ? OR q.status IN ('pending','requested') AND NOT ?) AND p.identity=?
        AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions WHERE owner=q.owner)
        AND s.activity_revision=?''', (job['owner'], job['number'], job['stamp'],
                dispatched, dispatched, job['identity'], job['activity'])).fetchone():
        raise StateConflict('空闲整理依据已变更')


def _candidates(db, owner, number):
    from .work_context import WorkContext

    report = WorkContext.patterns_for(db, owner, number)
    if not report['items'] or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='memories'").fetchone():
        return {}
    project = report['project']
    keys = [row[0] for row in db.execute("""SELECT key FROM memories
        WHERE key GLOB 'work_method_*' AND scope LIKE ?""", ('%:project:' + project,))]
    return {WorkContext.method_revision(0, project, group): bool(group['exceptions'])
            for group in report['items'] if not WorkContext.method_reviewed(keys, project, group)
            and not WorkContext.suggested_skill(db, project, group)}


def _unreviewed(db, owner, number):
    return bool(_candidates(db, owner, number))


def pending_methods(store, job):
    # 仅保存证据指纹，展示和确认时重新读取当前授权范围内的来源。
    if job['more']:
        return False
    with store.session() as db:
        db.execute('BEGIN')
        check(db, job, dispatched=True)
        return tuple(_candidates(db, job['owner'], job['number']))


def save(store, job, facts, *, dispatched=False, suggestions=False):
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        check(db, job, dispatched=dispatched)
        version = (job['previous'] or {}).get('version', 0) + 1
        pair = job['owner'], job['number']
        db.execute('''INSERT INTO main_dream_versions(owner,number,version,through,facts) VALUES (?,?,?,?,?)''',
                   (*pair, version, job['messages'][-1]['id'], json.dumps(facts, ensure_ascii=False)))
        db.execute('DELETE FROM main_dream_versions WHERE owner=? AND number=? AND version<=?', (*pair, version-3))
        if suggestions and not job['more']:
            if suggestions is True:
                suggestions = tuple(_candidates(db, *pair))
            db.executemany('INSERT INTO work_practice_candidates(owner,number,version,evidence) VALUES (?,?,?,?)',
                           ((*pair, version, key) for key in suggestions))
        db.execute("UPDATE main_dream_queue SET status=?,stamp=? WHERE stamp=?",
                   ('pending' if job['more'] else 'suggestions' if suggestions else 'done', uuid4().hex, job['stamp']))


def defer(store, job, status):
    with store.session() as db:
        db.execute("""UPDATE main_dream_queue SET status=?,updated=unixepoch() WHERE stamp=?
                      AND status IN ('pending','requested','running')""", (status, job['stamp']))

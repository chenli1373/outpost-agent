"""按总会话和工作事项保存空闲整理进度。版本只是可丢弃的派生数据。"""
from contextlib import nullcontext
from datetime import datetime
from hashlib import sha256

import json
from uuid import uuid4

from ...domain.work_dialogue import evidence_chunk, evidence_fragments, selected_title
from ...domain.work_summary import fact_key
from ...personalization.privacy import ensure_memory_safe
from ...personalization.retirement import SourceFilter, revision
from ..database import DispatchBudgetReached, StateConflict, Store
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
    updated REAL NOT NULL,
    PRIMARY KEY(owner,number),
    FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS dream_attempts (
    owner INTEGER, number INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT, next_run REAL NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner,number), FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS main_dream_versions (
    owner INTEGER, number INTEGER, version INTEGER, through INTEGER NOT NULL,
    facts TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(owner,number,version),
    FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
'''


def upgrade(db):
    # 只在校验旧版结构之后、签发新版升级记录之前执行。
    if 'progress' not in {row[1] for row in db.execute('PRAGMA table_info(main_dream_queue)')}:
        db.execute("ALTER TABLE main_dream_queue ADD COLUMN progress TEXT NOT NULL DEFAULT '{}'")
    db.execute('''CREATE TABLE IF NOT EXISTS dream_attempts (
        owner INTEGER, number INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT, next_run REAL NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT (unixepoch()),
        PRIMARY KEY(owner,number), FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
    )''')
    db.execute('DROP TRIGGER IF EXISTS dream_source_removed')
    db.execute("""CREATE TRIGGER dream_source_removed AFTER DELETE ON main_work_sources BEGIN
        DELETE FROM main_dream_versions WHERE owner=OLD.owner;
        UPDATE main_dream_queue SET stamp=hex(randomblob(16)),progress='{}',status=CASE
            WHEN status='running' THEN 'uncertain'
            WHEN status IN ('done','suggestions','requested') THEN 'pending'
            ELSE status END WHERE owner=OLD.owner;
    END""")


def _safe(text):
    try:
        ensure_memory_safe('work_summary', text)
        return True
    except StateConflict:
        return False


def _visible_title(db, policy, number, title, fallback='当前工作'):
    return (policy.work_text(db, number, title) if _safe(title) else '') or fallback


def _verified(db, owner, number, through, facts):
    # 摘要不是独立证据。历史版本、回退和下一批整理必须重新核对来源及当前可见性。
    ids = {ref['id'] for fact in facts for ref in (fact, fact.get('proposal')) if ref and ref['id'] <= through}
    if not ids or excluded(db, owner):
        return []
    policy = SourceFilter.load(db)
    # 多个事实常来自同一长消息。一次拆分、按原话查验，避免逐条重复扫描整段历史。
    users, replies = {}, {}
    for row in _messages(db, owner, number, 0, ids=ids):
        if not _safe(row['text']):
            continue
        text = policy.project(row['id'], row['text'])
        fragments = set(evidence_fragments(row['role'], text))
        if row['role'] == 'user':
            users[row['id']] = fragments
        elif row['role'] == 'assistant':
            replies[row['id']] = fragments
    verified = []
    for fact in facts:
        if fact['text'] not in users.get(fact['id'], ()):
            continue
        if proposal := fact.get('proposal'):
            if (proposal['id'] >= fact['id'] or not any(
                    selected_title(fact['text'], line) == proposal['text'] for line in replies.get(proposal['id'], ()))):
                continue
        verified.append(fact)
    return verified


def _version(db, owner, number, row):
    facts = _verified(db, owner, number, row['through'], json.loads(row['facts']))
    return dict(row) | {'facts': facts}


def latest(db, owner, number):
    if not number:
        return None
    row = db.execute('''SELECT version,through,facts,created FROM main_dream_versions
        WHERE owner=? AND number=? ORDER BY version DESC LIMIT 1''', (owner, number)).fetchone()
    if row:
        return _version(db, owner, number, row)


def _target(db, owner):
    # 自动关联的工作可能没有手动焦点。只在唯一时选择，不能默认选最新的一项。
    if number := work_items.focus(db, owner):
        return number
    rows = db.execute('SELECT number FROM main_work_items WHERE owner=? LIMIT 2', (owner,)).fetchall()
    return rows[0][0] if len(rows) == 1 else 0


def history(records, *, db=None):
    with (records.store.session() if db is None else nullcontext(db)) as db:
        if not db.in_transaction:
            db.execute('BEGIN')
        owner = records._current(db)
        number = _target(db, owner)
        rows = db.execute("""SELECT version,through,facts,created FROM main_dream_versions
            WHERE owner=? AND number=? ORDER BY version DESC LIMIT 2""", (owner, number)).fetchall()
        versions = [_version(db, owner, number, row) for row in rows]
    current = versions[0] if versions else None
    previous = versions[1] if len(versions) == 2 else None
    # 比较完整档案而非本次模型看到的节选，重复证据不算新要求。
    old, new = (previous['facts'], current['facts']) if previous else ([], [])
    before, after = ({fact_key(fact): fact for fact in values} for values in (old, new))
    return {'current': current, 'previous': previous,
            'added': [fact for key, fact in after.items() if key not in before],
            'removed': [fact for key, fact in before.items() if key not in after]}


def touch(db, owner, number, *, invalidate=False):
    if invalidate:
        db.execute('DELETE FROM main_dream_versions WHERE owner=? AND number=?', (owner, number))
        db.execute("UPDATE main_dream_queue SET progress='{}' WHERE owner=? AND number=?", (owner, number))
        db.execute("""UPDATE main_dream_queue SET status='uncertain',stamp=?
                      WHERE owner=? AND number=? AND status='running'""", (uuid4().hex, owner, number))
    # 普通追加不破坏已派发的批次；回执到达时重新核对完整前缀。未知结果只允许显式重试。
    db.execute('''INSERT INTO main_dream_queue(owner,number,stamp,status,updated)
        SELECT owner,?,?,'pending',unixepoch() FROM main_dream_policy WHERE owner=?
        ON CONFLICT(owner,number) DO UPDATE SET stamp=excluded.stamp,status=excluded.status,updated=excluded.updated
        WHERE main_dream_queue.status NOT IN ('running','uncertain')''',
               (number, uuid4().hex, owner))
    db.execute('''INSERT INTO dream_attempts(owner,number,attempts) VALUES (?,?,0)
        ON CONFLICT(owner,number) DO UPDATE SET last_error=NULL,next_run=0''', (owner, number))


def excluded(db, owner):
    return bool(db.execute('SELECT 1 FROM main_learning_exclusions WHERE owner=?', (owner,)).fetchone())


def exclude(db, owner):
    # 已接续会话可以引用本会话的原话，需要同步清除它们的派生摘要。
    db.execute("""INSERT OR IGNORE INTO main_learning_exclusions(owner)
        SELECT ? UNION SELECT owner FROM main_work_sources WHERE origin=?""", (owner, owner))
    db.execute('''DELETE FROM main_work_index WHERE message IN (SELECT id FROM main_conversation_messages
        WHERE session_id IN (SELECT owner FROM main_learning_exclusions))''')
    for table in ('main_dream_versions', 'main_dream_queue', 'main_dream_policy', 'dream_attempts'):
        db.execute(f'DELETE FROM {table} WHERE owner IN (SELECT owner FROM main_learning_exclusions)')


def inherit(db, owner, source):
    if excluded(db, source):
        exclude(db, owner)
        return
    # 交接冻结截至此时已提交的摘要，不复制原会话尚未执行的调用。新消息将按新会话独立入队。
    for table, fields in (('main_dream_policy', 'identity,idle'),
                          ('main_dream_versions', 'number,version,through,facts,created'),
                          ('work_practice_candidates', 'number,version,evidence'),
                          ('main_dream_queue', """number,hex(randomblob(16)),CASE
                              WHEN status='running' THEN 'uncertain'
                              WHEN status IN ('pending','requested') THEN 'paused' ELSE status END,updated,'{}'""")):
        db.execute(f'INSERT INTO {table} SELECT ?,{fields} FROM {table} WHERE owner=?', (owner, source))


def activity(db, owner):
    """Count records for this owner only, independently of the twelve-row UI limit."""
    works = db.execute('SELECT count(*) FROM main_work_items WHERE owner=?', (owner,)).fetchone()[0]
    summarized = db.execute('SELECT count(DISTINCT number) FROM main_dream_versions WHERE owner=?',
                            (owner,)).fetchone()[0]
    states = dict(db.execute('SELECT status,count(*) FROM main_dream_queue WHERE owner=? GROUP BY status',
                             (owner,)))
    return dict(works=works, summarized=summarized, states=states)


def background_budget(db):
    """各会话共享一个按本地日重置的整理子额度；不占用最后一次正式任务额度。"""
    daily = Store.daily_budget(db)
    limit = daily['limit'] or 0
    cap = max(1, limit // 4) if limit > 1 else 0
    bucket = 'dream:' + daily['day']
    usage = Store.dispatch_budget(db, 'work_dream', 0, bucket, cap)
    remaining = max(0, min(cap - usage['used'], limit - daily['used'] - 1))
    return dict(bucket=bucket, limit=cap, used=usage['used'], remaining=remaining)


def manage(records, action, model, identity, confirmation, idle=300, *, db=None):
    with (records.store.session() if db is None else nullcontext(db)) as db:
        if not db.in_transaction:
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
            db.execute("DELETE FROM settings WHERE key='memory_sweep'")
        if action == 'dream_on' and excluded(db, owner):
            raise StateConflict('本段对话已禁止学习。请先说“恢复这段对话的学习”。')
        result = control(db, owner, _target(db, owner), action, identity, idle)
        return dict(result, activity=activity(db, owner), private=excluded(db, owner), source_private=source_private,
                    model=model, confirmation=token, budget=records.store.daily_budget(db), background=background_budget(db))


def control(db, owner, number, action, identity, idle):
    policy = db.execute('SELECT * FROM main_dream_policy WHERE owner=?', (owner,)).fetchone()
    unchanged = action == 'dream_on' and bool(policy) and policy['identity'] == identity and policy['idle'] == idle
    if action == 'dream_on' and not unchanged:
        if policy and policy['identity'] != identity:
            db.execute('DELETE FROM main_dream_versions WHERE owner=?', (owner,))
            db.execute("UPDATE main_dream_queue SET progress='{}' WHERE owner=?", (owner,))
        db.execute('INSERT OR REPLACE INTO main_dream_policy VALUES (?,?,?)', (owner, identity, idle))
        for row in db.execute('SELECT number FROM main_work_items WHERE owner=?', (owner,)):
            touch(db, owner, row[0])
    elif action == 'dream_off':
        db.execute('DELETE FROM main_dream_versions WHERE owner=?', (owner,))
        db.execute('DELETE FROM main_dream_policy WHERE owner=?', (owner,))
        db.execute('DELETE FROM main_dream_queue WHERE owner=?', (owner,))
        db.execute('DELETE FROM dream_attempts WHERE owner=?', (owner,))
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
        db.execute("UPDATE main_dream_queue SET status='paused',progress='{}',stamp=? WHERE owner=? AND number=?",
                   (uuid4().hex, owner, number))
    policy = db.execute('SELECT * FROM main_dream_policy WHERE owner=?', (owner,)).fetchone()
    rows = db.execute('''SELECT i.title,q.number,q.status,a.attempts,a.last_error
        FROM main_dream_queue q JOIN main_work_items i USING(owner,number)
        LEFT JOIN dream_attempts a USING(owner,number)
        WHERE q.owner=? ORDER BY i.revision DESC LIMIT 12''', (owner,))
    queue = [dict(r) for r in rows]
    sources = SourceFilter.load(db)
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
        item['title'] = _visible_title(db, sources, item['number'], item['title'], '工作 #' + str(item['number']))
    target = db.execute('''SELECT i.title,q.status FROM main_work_items i LEFT JOIN main_dream_queue q USING(owner,number)
        WHERE i.owner=? AND i.number=?''', (owner, number)).fetchone() if number else None
    if target:
        target = dict(title=_visible_title(db, sources, number, target['title']), status=target['status'])
    return {'target': target, 'unchanged': unchanged, 'enabled': bool(policy), 'matches': bool(policy and policy['identity'] == identity),
            'idle': policy['idle'] if policy else idle, 'queue': queue,
            'snapshot': latest(db, owner, number)}


# 空闲整理的授权独立于聊天记忆共享，不能复用可能含有个人记忆的助手原文。
_LINKED = """(json_array_length(r.memory_ids)>0 OR
    coalesce(json_array_length(r.diagnostics,'$.history_memory_ids'),0)>0)"""


# 用于工作派生视图（消息别名 m）。实时聊天另按当轮授权校验依赖；
# 不把依赖个人记忆或来源已不可核对的助手回复固化为独立工作依据。
WORK_EVIDENCE = f"""(m.source!='reply' OR (
    (m.id>coalesce((SELECT CAST(value AS INTEGER) FROM settings WHERE key='legacy_recall_through'),0)
        OR EXISTS (SELECT 1 FROM main_conversation_memory_recall WHERE message=m.id))
    AND NOT EXISTS (SELECT 1 FROM main_conversation_memory_recall r WHERE r.message=m.id AND {_LINKED})))"""


def legacy_through(db):
    row = db.execute("SELECT value FROM settings WHERE key='legacy_recall_through'").fetchone()
    return int(row[0]) if row else 0


def _messages(db, owner, number, after, *, ids=None):
    selected = 'AND m.id IN (SELECT value FROM json_each(?))' if ids is not None else ''
    params = (json.dumps(sorted(ids)),) if ids is not None else ()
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
        WHERE w.number=? AND m.id>? {selected}
        AND {WORK_EVIDENCE}
        AND m.source IN ('user','reply') AND coalesce(c.replacement,'x')!=''
        ORDER BY m.id LIMIT ?''', (owner, owner, owner, owner, number, after, *params,
                                  len(ids) if ids is not None else 25))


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


# 领取、派发和提交使用同一来源边界。前台活动决定何时让路，不决定哪一个会话拥有授权。
_SCOPE = """SELECT q.*,i.state,i.title,p.identity,p.idle,m.model_selection,s.activity_revision AS activity
    FROM main_dream_queue q JOIN main_dream_policy p USING(owner)
    JOIN main_work_items i USING(owner,number)
    JOIN main_conversation_sessions m ON m.id=q.owner AND m.archived=0 AND m.work_thread=0
    JOIN proactive_chat_state s ON s.id=1
    WHERE NOT EXISTS (SELECT 1 FROM proactive_chat_sessions a WHERE a.session_id=q.owner)
      AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions e WHERE e.owner=q.owner)
      AND NOT EXISTS (SELECT 1 FROM main_work_sources x JOIN main_learning_exclusions e ON e.owner=x.origin
                      WHERE x.owner=q.owner)"""


def still_authorized(records, job):
    """会话、授权或工作变更后只中止失效的批次，不打断其他会话的在途请求。"""
    with records.store.session() as db:
        db.execute('BEGIN')
        if job['source_revision'] != revision(db):
            return False
        row = db.execute(_SCOPE + ' AND q.owner=? AND q.number=?', (job['owner'], job['number'])).fetchone()
        return bool(row and row['identity'] == job['identity'] and row['model_selection'] == job['model_selection']
                    and (row['stamp'] == job['stamp'] or row['status'] == 'running'))


def recover_stale(db, *, now=None, timeout=900):
    """把进程重启后遗留的 running 批次变成需人工确认的 uncertain。

    不自动重放已计费的调用，避免网络超时与进程崩溃造成重复整理。
    """
    now = datetime.now().timestamp() if now is None else float(now)
    return db.execute("""UPDATE main_dream_queue
        SET status='uncertain',stamp=hex(randomblob(16)),updated=?
        WHERE status='running' AND updated<?""", (now, now - timeout)).rowcount


def next_batch(records):
    with records.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        recover_stale(db)
        if not db.execute("SELECT 1 FROM main_dream_queue WHERE status IN ('pending','requested')").fetchone():
            return
        budget = background_budget(db)
        if not budget['remaining']:
            return
        activity = db.execute('SELECT activity_at FROM proactive_chat_state WHERE id=1').fetchone()[0]
        last = datetime.fromisoformat(activity).timestamp() if activity else 0
        rows = db.execute(_SCOPE + """ AND (q.status='requested' OR
                (q.status='pending' AND coalesce((SELECT next_run FROM dream_attempts a WHERE a.owner=q.owner AND a.number=q.number),0)<=? AND max(q.updated,?)+p.idle<=?))
            ORDER BY q.status='requested' DESC,q.updated,i.state='当前' DESC,i.revision DESC,q.owner,q.number
            LIMIT 16""", (records.clock().timestamp(), last, records.clock().timestamp())).fetchall()
        for row in rows:
            batch = _materialize(db, row)
            if isinstance(batch, dict):
                return dict(batch, quota=(0, budget['bucket'], budget['limit']))
            db.execute('UPDATE main_dream_queue SET status=? WHERE stamp=?', (batch, row['stamp']))


def _materialize(db, row):
    owner = row['owner']
    previous = latest(db, owner, row['number'])
    after = previous['through'] if previous else 0
    progress = json.loads(row['progress'])
    if progress.get('through'):
        after = progress['through']
        facts = _verified(db, owner, row['number'], after, progress['facts'])
        previous = dict(previous or {'version': 0}, through=after, facts=facts)
        progress = {}
    partial = None
    messages, size = [], 0
    skipped = False
    policy = SourceFilter.load(db)
    # 只有用户原话能产生新事实。跨页时只带最近一条可核对的方案，不派发纯助手批次。
    prior = _messages(db, owner, row['number'], after - 1).fetchone() if after else None
    if prior and (prior['id'] != after or prior['role'] != 'assistant' or not _safe(prior['text'])):
        prior = None
    if prior:
        prior = dict(prior, text=policy.project(after, prior['text']))
    for message in _pages(db, owner, row['number'], after):
        if not _safe(message['text']):
            skipped = True
            prior = None
            continue
        raw = message['text']
        text = policy.project(message['id'], raw)
        if not text.strip():
            prior = None
            continue
        message = dict(message, text=text)
        if not messages and message['role'] == 'assistant':
            prior = message
            continue
        if not messages and (progress or len(raw) > 10000):
            # 单条过长时先暂存本条增量，整条完成前不推进对外可见的消息水位。
            # 游标基于原文，不因已处理片段中的个人事实被撤销而漂移。
            digest = sha256(raw.encode()).hexdigest()
            offset = 0
            if progress:
                if progress['id'] != message['id'] or progress['digest'] != digest:
                    return 'uncertain'
                offset = progress['offset']
                facts = _verified(db, owner, row['number'], message['id'], progress['facts'])
                previous = dict(previous or {'version': 0, 'through': after}, facts=facts)
                prior = None
            while offset < len(raw):
                chunk = evidence_chunk(raw, offset, 10000)
                if not chunk:
                    return 'oversize'
                offset += len(chunk)
                visible = policy.project(message['id'], chunk)
                if visible.strip():
                    break
            else:
                progress = {}
                continue
            message = dict(message, text=visible)
            if offset < len(raw):
                partial = dict(id=message['id'], offset=offset, digest=digest)
                messages.append(message)
                break
        size += len(message['text'])
        if size > 10000 or len(messages) >= 24:
            break
        messages.append(dict(message))
    else:
        message = None
    if not messages:
        return 'oversize' if message else 'sensitive' if skipped else 'done'
    if prior and 0 < len(prior['text']) <= 2000:
        messages.insert(0, dict(prior))
    title = _visible_title(db, policy, row['number'], row['title'])
    return dict(row) | {'title': title, 'messages': messages, 'previous': previous,
                        'partial': partial, 'more': message is not None, 'source_revision': revision(db)}


def claim(db, job, stamp):
    # 与额度预留同事务。另一派发者即使已读取相同批次，也无法再次领取。
    check(db, job)
    budget = background_budget(db)
    if not budget['remaining'] or job['quota'] != (0, budget['bucket'], budget['limit']):
        raise DispatchBudgetReached('dream_budget_exhausted', 'Dreaming')
    db.execute("""UPDATE main_dream_queue SET status='running',stamp=?,updated=unixepoch() WHERE stamp=?""", (stamp, job['stamp']))
    db.execute('''INSERT INTO dream_attempts(owner,number,attempts,last_error,next_run,updated)
        VALUES (?,?,1,NULL,0,unixepoch()) ON CONFLICT(owner,number) DO UPDATE SET
        attempts=attempts+1,last_error=NULL,next_run=0,updated=unixepoch()''', (job['owner'], job['number']))


def check(db, job, *, dispatched=False):
    row = db.execute(_SCOPE + ' AND q.owner=? AND q.number=? AND q.stamp=?',
                     (job['owner'], job['number'], job['stamp'])).fetchone()
    expected = ('running',) if dispatched else ('pending', 'requested')
    # 不只核对队列戳。重新读取本批的有效原文、上版和模型，防止成员变化或原文变更后旧结果落库。
    snapshot = {key: value for key, value in job.items() if key != 'quota'}
    if not row or row['status'] not in expected:
        raise StateConflict('空闲整理依据已变更')
    current = _materialize(db, row)
    if not isinstance(current, dict):
        raise StateConflict('空闲整理原文已失效')
    snapshot['status'] = row['status']
    # 领取会更新运行心跳；这是调度元数据，不是本批次的语义输入。
    snapshot.pop('updated', None)
    appended = False
    if dispatched:
        # 前台活动只阻止新派发，不丢弃已付费且依据不变的结果。只允许在原文末尾追加。
        snapshot['activity'] = row['activity']
        count = len(job['messages'])
        if not job['more']:
            appended = current['more'] or len(current['messages']) > count
            current = dict(current, messages=current['messages'][:count], more=False)
    if isinstance(current, dict):
        current.pop('updated', None)
    if current != snapshot:
        raise StateConflict('空闲整理依据已变更')
    return appended


def practice_groups(db, owner, number):
    """在当前会话重新核对来源，沿用交接前后稳定的证据标识。"""
    from .work_context import WorkContext

    report = WorkContext.patterns_for(db, owner, number)
    if not report['items'] or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='memories'").fetchone():
        return {}
    project = report['project']
    keys = [row[0] for row in db.execute("""SELECT key FROM memories
        WHERE key GLOB 'work_method_*' AND scope LIKE ?""", ('%:project:' + project,))]
    # 验收是历史事实，不代表当前仍有权引用该材料；反例也不能静默漏掉。
    tasks = {source['task'] for group in report['items'] for source in group['support'] + group['exceptions']}
    available = {row[0] for row in db.execute("""SELECT t.id FROM runtime_tasks t
        JOIN runtime_permissions g ON g.task_id=t.id
        WHERE t.id IN (SELECT value FROM json_each(?)) AND t.status='completed'
        AND t.session_deleted_at IS NULL AND NOT t.session_archived
        AND (g.state='declared' OR (g.state='authorized' AND julianday(g.expires_at)>julianday('now')))
        AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='material_scope_reset')""",
        (json.dumps(sorted(tasks)),))}
    return {WorkContext.method_revision(0, project, group): group
            for group in report['items']
            if all(source['task'] in available for source in group['support'] + group['exceptions'])
            and not WorkContext.method_reviewed(keys, project, group)
            and not WorkContext.suggested_skill(db, project, group)}


def _candidates(db, owner, number):
    return {key: bool(group['exceptions']) for key, group in practice_groups(db, owner, number).items()}


def _unreviewed(db, owner, number):
    return bool(_candidates(db, owner, number))


def pending_methods(store, job):
    # 仅保存证据指纹，展示和确认时重新读取当前授权范围内的来源。
    if job['more']:
        return False
    with store.session() as db:
        db.execute('BEGIN')
        check(db, job)
        return tuple(_candidates(db, job['owner'], job['number']))


def save(store, job, facts, *, dispatched=False, suggestions=False):
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        checkpoint(db, job, facts, dispatched=dispatched, suggestions=suggestions)


def checkpoint(db, job, facts, *, dispatched, suggestions):
    appended = check(db, job, dispatched=dispatched)
    version = (job['previous'] or {}).get('version', 0) + 1
    pair = job['owner'], job['number']
    if _verified(db, *pair, job['messages'][-1]['id'], facts) != facts:
        raise StateConflict('工作摘要来源已失效')
    if job['partial'] or appended:
        # 在途追加可能包含更正，先保存续办位置，不把旧结论作为最新摘要发布。
        cursor = job['partial'] or {'through': job['messages'][-1]['id']}
        progress = json.dumps(dict(cursor, facts=facts), ensure_ascii=False)
        db.execute("""UPDATE main_dream_queue SET status='pending',stamp=?,progress=?,updated=unixepoch()
                      WHERE stamp=?""", (uuid4().hex, progress, job['stamp']))
        return
    db.execute('''INSERT INTO main_dream_versions(owner,number,version,through,facts) VALUES (?,?,?,?,?)''',
               (*pair, version, job['messages'][-1]['id'], json.dumps(facts, ensure_ascii=False)))
    db.execute('DELETE FROM main_dream_versions WHERE owner=? AND number=? AND version<=?', (*pair, version-3))
    if suggestions and not job['more']:
        if suggestions is True:
            suggestions = tuple(_candidates(db, *pair))
        db.executemany('INSERT INTO work_practice_candidates(owner,number,version,evidence) VALUES (?,?,?,?)',
                       ((*pair, version, key) for key in suggestions))
    db.execute("UPDATE main_dream_queue SET status=?,stamp=?,progress='{}',updated=unixepoch() WHERE stamp=?",
               ('pending' if job['more'] else 'suggestions' if suggestions else 'done', uuid4().hex, job['stamp']))


def defer(store, job, status, error=None):
    with store.session() as db:
        transition(db, job, status, error)


def transition(db, job, status, error=None):
    """更新批次状态；失败原因只保存可审计的类别，不保存模型原文。"""
    db.execute("""UPDATE main_dream_queue
        SET status=?,updated=unixepoch()
        WHERE stamp=? AND status IN ('pending','requested','running')""", (status, job['stamp']))
    db.execute('''INSERT INTO dream_attempts(owner,number,last_error,next_run,updated)
        VALUES (?,?,?,CASE WHEN ?='pending' THEN unixepoch() ELSE 0 END,unixepoch())
        ON CONFLICT(owner,number) DO UPDATE SET last_error=excluded.last_error,
        next_run=excluded.next_run,updated=excluded.updated''',
        (job['owner'], job['number'], error, status))


def maintain_next(db, after):
    """按工作清理无效派生引用。保留原始消息、暂停状态和已提交的处理位置。"""
    # 队列不是版本的父记录。两个主键游标各取下一项，不扫描或物化全部历史。
    queued = db.execute('''SELECT owner,number,progress FROM main_dream_queue
        WHERE (owner,number)>(?,?) ORDER BY owner,number LIMIT 1''', after).fetchone()
    saved = db.execute('''SELECT owner,number FROM main_dream_versions
        WHERE (owner,number)>(?,?) ORDER BY owner,number LIMIT 1''', after).fetchone()
    pair = min((row[:2] for row in (queued, saved) if row), default=None)
    if not pair:
        return None
    authorized = db.execute('''SELECT 1 FROM main_dream_policy WHERE owner=? AND NOT EXISTS (
        SELECT 1 FROM main_work_sources s JOIN main_learning_exclusions e ON s.origin=e.owner WHERE s.owner=?)
        AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions WHERE owner=?)''', (pair[0],)*3).fetchone()
    if not authorized:
        db.execute('DELETE FROM main_dream_versions WHERE owner=? AND number=?', pair)
        db.execute("UPDATE main_dream_queue SET progress='{}' WHERE owner=? AND number=? AND progress!='{}'", pair)
        return pair
    versions = db.execute('''SELECT version,through,facts FROM main_dream_versions
        WHERE owner=? AND number=? ORDER BY version DESC''', pair).fetchall()
    for version in versions:
        facts = json.loads(version['facts'])
        current = _verified(db, *pair, version['through'], facts)
        if current != facts:
            db.execute('''UPDATE main_dream_versions SET facts=? WHERE owner=? AND number=? AND version=?''',
                       (json.dumps(current, ensure_ascii=False), *pair, version['version']))
    candidates = db.execute('''SELECT version,evidence FROM work_practice_candidates
        WHERE owner=? AND number=?''', pair).fetchall()
    if candidates:
        valid = _candidates(db, *pair)
        db.executemany('''DELETE FROM work_practice_candidates
            WHERE owner=? AND number=? AND version=? AND evidence=?''',
            ((*pair, version, key) for version, key in candidates if key not in valid))
        # 不能把清空后的新队列误判为没有候选指纹的旧版队列。
        newest = versions[0]['version']
        keys = {key for version, key in candidates if version == newest}
        if keys and keys.isdisjoint(valid):
            db.execute("""UPDATE main_dream_queue SET status='done'
                WHERE owner=? AND number=? AND status='suggestions'""", pair)
    progress = json.loads(queued['progress']) if queued and queued[:2] == pair else {}
    if progress:
        current = _verified(db, *pair, progress.get('through') or progress['id'], progress['facts'])
        if current != progress['facts']:
            progress['facts'] = current
            db.execute('UPDATE main_dream_queue SET progress=? WHERE owner=? AND number=?',
                       (json.dumps(progress, ensure_ascii=False), *pair))
    return pair

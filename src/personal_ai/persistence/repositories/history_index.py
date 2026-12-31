"""Rebuildable local history metadata; original messages remain authoritative."""

from datetime import datetime, timezone
from hashlib import sha256
import json

from ..database import StateConflict
from ...personalization.privacy import ensure_memory_safe
from ...personalization.retrieval import search_terms


# Bump after changing metadata shape, lexical normalization or the privacy gate.
INDEX_VERSION = 1


def initialize_history_index(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS runtime_history_index (
            task_id INTEGER PRIMARY KEY REFERENCES runtime_tasks(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('ready','excluded')),
            summary TEXT,
            term_hashes TEXT NOT NULL,
            indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS runtime_history_age ON runtime_history_index(indexed_at);
        CREATE TABLE IF NOT EXISTS runtime_history_index_maintenance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_scope TEXT,
            project_digest TEXT,
            cleared_count INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TRIGGER IF NOT EXISTS runtime_history_message_insert
        AFTER INSERT ON runtime_messages WHEN NEW.role IN ('user','assistant')
        BEGIN
            DELETE FROM runtime_history_index WHERE task_id=(
                SELECT task_id FROM runtime_sessions WHERE id=NEW.session_id AND role='executor');
        END;
        CREATE TRIGGER IF NOT EXISTS runtime_history_message_update
        AFTER UPDATE OF content,input_text,role,session_id,created_at ON runtime_messages
        BEGIN
            DELETE FROM runtime_history_index WHERE task_id IN (
                SELECT task_id FROM runtime_sessions WHERE id IN (OLD.session_id,NEW.session_id) AND role='executor');
        END;
        CREATE TRIGGER IF NOT EXISTS runtime_history_message_delete
        AFTER DELETE ON runtime_messages WHEN OLD.role IN ('user','assistant')
        BEGIN
            DELETE FROM runtime_history_index WHERE task_id=(
                SELECT task_id FROM runtime_sessions WHERE id=OLD.session_id AND role='executor');
        END;
        CREATE TRIGGER IF NOT EXISTS runtime_history_session_update
        AFTER UPDATE OF task_id,role ON runtime_sessions
        BEGIN
            DELETE FROM runtime_history_index WHERE task_id IN (OLD.task_id,NEW.task_id);
        END;
        CREATE TRIGGER IF NOT EXISTS runtime_history_session_delete
        BEFORE DELETE ON runtime_sessions
        BEGIN
            DELETE FROM runtime_history_index WHERE task_id=OLD.task_id;
        END;
        CREATE TRIGGER IF NOT EXISTS runtime_history_title_update
        AFTER UPDATE OF goal ON runtime_tasks
        BEGIN
            DELETE FROM runtime_history_index WHERE task_id=NEW.id;
        END;
    ''')
    if 'before_time' not in {row[1] for row in db.execute('PRAGMA table_info(runtime_history_index_maintenance)')}:
        db.execute('ALTER TABLE runtime_history_index_maintenance ADD COLUMN before_time TEXT')


def _digest(term):
    return sha256(term.encode('utf-8')).hexdigest()


def _build(db, task):
    rows = db.execute('''SELECT s.id AS session_id,m.role,m.content,m.input_text,m.created_at
                         FROM runtime_sessions s JOIN runtime_messages m ON m.session_id=s.id
                         WHERE s.task_id=? AND s.role='executor' AND m.role IN ('user','assistant')
                         ORDER BY m.id''', (task['id'],)).fetchall()
    metadata = {
        'task_id': task['id'], 'session_id': None, 'session_ids': [], 'title': task['goal'][:100],
        'message_count': 0, 'user_messages': 0, 'assistant_messages': 0,
        'first_message_at': rows[0]['created_at'] if rows else None,
        'last_message_at': rows[-1]['created_at'] if rows else None,
    }
    terms = set()
    state = 'ready'
    try:
        ensure_memory_safe('history', task['goal'])
        terms.update(search_terms(task['goal']))
        for row in rows:
            ensure_memory_safe('history', row['content'])
            if row['input_text'] is not None:
                ensure_memory_safe('history', row['input_text'])
            content = row['input_text'] if row['input_text'] is not None else row['content']
            terms.update(search_terms(content))
            if row['session_id'] not in metadata['session_ids']:
                metadata['session_ids'].append(row['session_id'])
            metadata['session_id'] = row['session_id']
            metadata['message_count'] += 1
            metadata[f"{row['role']}_messages"] += 1
    except StateConflict:
        # Keep only exclusion state; neither unsafe title nor lexical derivatives are cached.
        metadata, terms, state = None, set(), 'excluded'
    db.execute('''INSERT OR REPLACE INTO runtime_history_index(task_id,version,state,summary,term_hashes)
                  VALUES (?,?,?,?,?)''',
               (task['id'], INDEX_VERSION, state,
                json.dumps(metadata, ensure_ascii=False) if metadata is not None else None,
                json.dumps(sorted(_digest(term) for term in terms))))


def _indexed_task(store, number, clauses, args):
    """Read a current index without taking a write lock; rebuild only when needed."""
    with store.session() as db:
        db.execute('BEGIN')
        task = db.execute(f"SELECT * FROM runtime_tasks WHERE id=? AND {' AND '.join(clauses)}",
                          [number, *args]).fetchone()
        if task is None:
            return None, None
        cached = db.execute('SELECT * FROM runtime_history_index WHERE task_id=?', (number,)).fetchone()
        if cached is not None and cached['version'] == INDEX_VERSION:
            return task, cached

    # A rebuild is the only write path. Re-check under the lock because another
    # reader may have rebuilt this task between the two transactions.
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        task = db.execute(f"SELECT * FROM runtime_tasks WHERE id=? AND {' AND '.join(clauses)}",
                          [number, *args]).fetchone()
        if task is None:
            return None, None
        cached = db.execute('SELECT * FROM runtime_history_index WHERE task_id=?', (number,)).fetchone()
        if cached is None or cached['version'] != INDEX_VERSION:
            _build(db, task)
            cached = db.execute('SELECT * FROM runtime_history_index WHERE task_id=?', (number,)).fetchone()
        return task, cached


def search_history_index(store, query='', *, observation_scope=None, project_digest=None, limit=20):
    terms = search_terms(query)
    if query.strip() and not terms:
        return []
    clauses, args = ["mode='interactive'", 'session_deleted_at IS NULL'], []
    for name, value in (('observation_scope', observation_scope), ('project_digest', project_digest)):
        if value is not None:
            clauses.append(f'{name}=?')
            args.append(value)
    with store.session() as db:
        numbers = [row['id'] for row in db.execute(
            f"SELECT id FROM runtime_tasks WHERE {' AND '.join(clauses)} ORDER BY id DESC", args)]
    results = []
    for number in numbers:
        task, cached = _indexed_task(store, number, clauses, args)
        if task is None or cached['state'] == 'excluded':
            continue
        item = json.loads(cached['summary'])
        if not item['message_count']:
            continue
        hashes = set(json.loads(cached['term_hashes']))
        overlap = sorted(term for term in terms if _digest(term) in hashes)
        if terms and not overlap:
            continue
        results.append(item | {'status': task['status'], 'observation_scope': task['observation_scope'],
                               'project_digest': task['project_digest'], 'match_terms': overlap,
                               'index_state': cached['state'], 'index_version': cached['version'],
                               'indexed_at': cached['indexed_at'],
                               'summary_digest': sha256(cached['summary'].encode('utf-8')).hexdigest()})
        # Without a query, task order is already the requested recency order.
        # Stop after enough usable rows so browsing history does not rebuild the whole project.
        if not terms and len(results) >= limit:
            break
    results.sort(key=lambda item: (-len(item['match_terms']), -item['task_id']))
    return results[:limit]


def history_index_status(store, *, observation_scope, project_digest):
    """Inspect derived index state without rebuilding or reading message content."""
    with store.session() as db:
        rows = db.execute('''SELECT CASE
                                WHEN i.task_id IS NULL THEN 'pending'
                                WHEN i.version<>? THEN 'stale'
                                ELSE i.state END AS state, COUNT(*) AS count
                             FROM runtime_tasks t
                             LEFT JOIN runtime_history_index i ON i.task_id=t.id
                             WHERE t.mode='interactive' AND t.session_deleted_at IS NULL
                                AND t.observation_scope=? AND t.project_digest=?
                             GROUP BY 1''', (INDEX_VERSION, observation_scope, project_digest)).fetchall()
    counts = dict.fromkeys(('pending', 'ready', 'excluded', 'stale'), 0)
    counts.update({row['state']: row['count'] for row in rows})
    return {'observation_scope': observation_scope, 'project_digest': project_digest,
            'index_version': INDEX_VERSION, 'counts': counts, 'total': sum(counts.values())}


def clear_history_index(store, *, observation_scope=None, project_digest=None, reason='manual',
                        before=None, dry_run=False):
    """Clear only derived history metadata; source tasks and messages stay intact."""
    if (observation_scope is None) != (project_digest is None):
        raise ValueError('observation_scope and project_digest must be provided together')
    if not reason or len(reason) > 200:
        raise ValueError('reason must be a non-empty short value')
    clauses, args = [], []
    if before is not None:
        cutoff = datetime.fromisoformat(before)
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError('before 必须是带时区的 ISO 8601 时间')
        cutoff = cutoff.astimezone(timezone.utc)
        before = cutoff.isoformat()
        # indexed_at 由 SQLite 以 UTC 秒级文本生成，直接比较避免 julianday 丢失微秒边界。
        clauses.append('i.indexed_at < ?')
        args.append(cutoff.replace(tzinfo=None).isoformat(sep=' '))
    if observation_scope is not None:
        clauses.extend(('t.observation_scope=?', 't.project_digest=?'))
        args.extend((observation_scope, project_digest))
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        count = db.execute(
            'SELECT COUNT(*) FROM runtime_history_index i JOIN runtime_tasks t ON t.id=i.task_id' + where,
            args,
        ).fetchone()[0]
        result = {'matched_count': count, 'cleared_count': 0 if dry_run else count,
                  'observation_scope': observation_scope, 'project_digest': project_digest,
                  'reason': reason, 'index_version': INDEX_VERSION, 'before': before, 'dry_run': dry_run}
        if dry_run:
            return result
        if clauses:
            db.execute(
                'DELETE FROM runtime_history_index WHERE task_id IN '
                '(SELECT i.task_id FROM runtime_history_index i JOIN runtime_tasks t ON t.id=i.task_id '
                + where + ')', args,
            )
        else:
            db.execute('DELETE FROM runtime_history_index')
        db.execute(
            'INSERT INTO runtime_history_index_maintenance '
            '(observation_scope,project_digest,cleared_count,reason,before_time) VALUES (?,?,?,?,?)',
            (observation_scope, project_digest, count, reason, before),
        )
        return result


def history_index_maintenance(store, *, observation_scope, project_digest, limit=20):
    """Read maintenance audit rows without exposing indexed message content."""
    if not 1 <= limit <= 100:
        raise ValueError('limit must be between 1 and 100')
    with store.session() as db:
        rows = db.execute(
            '''SELECT id,observation_scope,project_digest,cleared_count,reason,created_at,before_time
               FROM runtime_history_index_maintenance
               WHERE observation_scope=? AND project_digest=?
               ORDER BY id DESC LIMIT ?''',
            (observation_scope, project_digest, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def cold_cache_batch(db, *, preview=True):
    """Only rebuildable summaries. Re-evaluate eligibility inside each short write transaction."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='runtime_history_index'").fetchone():
        return 0
    if not preview:
        db.execute('BEGIN IMMEDIATE')
    rows = db.execute("""SELECT i.task_id FROM runtime_history_index i JOIN runtime_tasks t ON t.id=i.task_id
        WHERE i.indexed_at<datetime('now','-30 days') AND t.status='completed' AND i.state='ready'
        ORDER BY i.indexed_at LIMIT 64""").fetchall()
    if rows and not preview:
        db.executemany('DELETE FROM runtime_history_index WHERE task_id=?', [(r[0],) for r in rows])
        db.execute("""INSERT INTO runtime_history_index_maintenance(cleared_count,reason)
            VALUES(?,'storage_pressure')""", (len(rows),))
    return len(rows)

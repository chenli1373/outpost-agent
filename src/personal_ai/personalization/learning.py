"""Incremental local learning from project feedback. Never dispatch a model or grant sharing."""
from hashlib import sha256
from pathlib import Path
import json
import time

from ..domain.preference import practice_key
from ..persistence.database import StateConflict
from ..rsi.diagnosis import feedback_kind, decision
from .memory import MemoryValue
from .privacy import ensure_memory_safe


SCHEMA = '''
CREATE TABLE IF NOT EXISTS feedback_evidence (
    note INTEGER PRIMARY KEY REFERENCES runtime_artifact_notes(id) ON DELETE CASCADE,
    scope TEXT NOT NULL, slot TEXT NOT NULL, setting TEXT NOT NULL,
    kind TEXT NOT NULL, choices TEXT NOT NULL, recorded INTEGER NOT NULL,
    pending INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS feedback_pending ON feedback_evidence(pending,note);
CREATE INDEX IF NOT EXISTS feedback_group ON feedback_evidence(scope,slot);
CREATE TABLE IF NOT EXISTS learned_preferences (
    memory_id INTEGER PRIMARY KEY, scope TEXT NOT NULL, slot TEXT NOT NULL,
    setting TEXT NOT NULL, evidence TEXT NOT NULL, decided INTEGER, reason TEXT
);
CREATE INDEX IF NOT EXISTS learned_slot ON learned_preferences(scope,slot,memory_id);
CREATE TRIGGER IF NOT EXISTS forget_feedback_source AFTER DELETE ON feedback_evidence BEGIN
    UPDATE learned_preferences SET reason='source_removed', evidence='[]'
        WHERE scope=OLD.scope AND slot=OLD.slot AND OLD.note IN (SELECT value FROM json_each(evidence));
END;
CREATE TRIGGER IF NOT EXISTS feedback_accepted AFTER UPDATE OF status ON runtime_artifacts
WHEN NEW.status='accepted' AND OLD.status!='accepted' BEGIN
    UPDATE feedback_evidence SET pending=1 WHERE note IN
        (SELECT id FROM runtime_artifact_notes WHERE artifact_id=NEW.id);
END;
'''


def digest(value):
    return sha256(value.encode()).hexdigest()


def record(db, scope, note, text, choices):
    kind = feedback_kind(text, choice=bool(choices))
    if choices:
        if (any(not x.strip() or len(x) > 240 for x in choices) or len(set(choices)) != len(choices)
                or len(choices) < 2 or text not in choices):
            raise StateConflict('请核对可选项与实际选择。')
        for item in choices:
            ensure_memory_safe('choice', item)
    slot, value = practice_key(text)
    group = json.dumps(sorted(choices), ensure_ascii=False) if choices else slot or value
    db.execute('''INSERT INTO feedback_evidence(note,scope,slot,setting,kind,choices,recorded)
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(note) DO NOTHING''',
        (note, scope, digest(group), digest(value), kind, json.dumps(choices), int(time.time())))
    saved = db.execute('SELECT kind,choices FROM feedback_evidence WHERE note=?', (note,)).fetchone()
    if json.loads(saved['choices']) != list(choices):
        raise StateConflict('这条意见已记录，原来的选项不同。')
    return decision(f'note:{note}', saved['kind'] if scope or saved['kind'] != 'preference' else 'task')


def sources(db, scope, slot):
    return db.execute('''SELECT e.note,e.setting,e.recorded,n.text,t.id task_id,a.id artifact_id
        FROM feedback_evidence e JOIN runtime_artifact_notes n ON n.id=e.note
        JOIN runtime_artifacts a ON a.id=n.artifact_id JOIN runtime_tasks t ON t.id=a.task_id
        WHERE e.scope=? AND e.slot=? AND e.kind='preference' AND a.status='accepted'
        AND t.status='completed' AND t.session_deleted_at IS NULL ORDER BY e.note DESC''', (scope, slot)).fetchall()


def evidence(db, number):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='learned_preferences'").fetchone():
        return None
    return db.execute('SELECT * FROM learned_preferences WHERE memory_id=?', (number,)).fetchone()


def valid(db, row):
    link = evidence(db, row['id'])
    if not link or link['scope'] != row['scope'] or link['reason'] == 'source_removed':
        return False
    current = sources(db, link['scope'], link['slot'])
    if row['status'] == 'candidate' and any(x['setting'] != link['setting'] for x in current):
        return False
    required = set(json.loads(link['evidence']))
    return bool(required) and required.issubset({x['note'] for x in current if x['setting'] == link['setting']})


def conflict(db, scope, text):
    slot, value = practice_key(text)
    for row in db.execute("SELECT value FROM memories WHERE scope=? AND status='confirmed'", (scope,)):
        key, previous = practice_key(row[0])
        if slot == key and (slot or previous == value):
            return True
    return False


def consolidate(memory, limit=16):
    """Checkpoint one dirty group per transaction. Expiration uses the existing read-time filter."""
    for _ in range(limit):
        with memory.store.session() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='feedback_evidence'").fetchone():
                return
            db.execute('BEGIN IMMEDIATE')
            entry = db.execute('SELECT * FROM feedback_evidence WHERE pending=1 ORDER BY note LIMIT 1').fetchone()
            if not entry:
                return
            scope, slot = entry['scope'], entry['slot']
            db.execute('UPDATE feedback_evidence SET pending=0 WHERE scope=? AND slot=?', (scope, slot))
            if not scope:
                continue
            rows = sources(db, scope, slot)
            previous = db.execute('''SELECT l.*,m.status FROM learned_preferences l LEFT JOIN memories m ON m.id=l.memory_id
                WHERE l.scope=? AND l.slot=? ORDER BY l.memory_id DESC LIMIT 1''', (scope, slot)).fetchone()
            now = int(time.time())
            if previous:
                if previous['status'] != 'disabled' or previous['reason'] != 'dismiss' or now < previous['decided'] + 30*86400:
                    continue
                rows = [r for r in rows if r['recorded'] > previous['decided']]
            if len({r['task_id'] for r in rows}) < 2 or len({r['setting'] for r in rows}) != 1:
                continue
            first = rows[0]
            if conflict(db, scope, first['text']):
                continue
            value = MemoryValue(scope=scope, key='learned_' + slot, text=first['text'], kind='feedback')
            number = memory.insert(db, value, 'candidate', None)
            db.execute('UPDATE memories SET expires_at=? WHERE id=?', (now+30*86400, number))
            db.execute('INSERT INTO learned_preferences VALUES (?,?,?,?,?,NULL,NULL)',
                       (number, scope, slot, first['setting'], json.dumps([r['note'] for r in rows])))


def origin(db, link):
    notes = set(json.loads(link['evidence']))
    tasks = sorted({r['task_id'] for r in sources(db, link['scope'], link['slot']) if r['note'] in notes})
    if not tasks:
        return dict(project='原项目', tasks=[])
    label = db.execute("""SELECT json_extract(detail,'$.label') FROM runtime_events
                       WHERE task_id=? AND type='work_progress_project' ORDER BY id DESC LIMIT 1""", (tasks[0],)).fetchone()
    directory = db.execute('SELECT directory FROM runtime_project_sessions WHERE task_id=?', (tasks[0],)).fetchone()
    name = label[0] if label else Path(directory[0]).name if directory else f'任务 #{tasks[0]} 所在的项目'
    return dict(project=name, tasks=tasks)


def pending(memory):
    consolidate(memory)
    with memory.store.session() as db:
        db.execute('BEGIN')
        items = []
        for row in db.execute('''SELECT m.*,l.slot,l.evidence FROM memories m JOIN learned_preferences l ON m.id=l.memory_id
                WHERE m.status='candidate' AND m.expires_at>? ORDER BY m.id DESC''', (int(time.time()),)):
            if valid(db, row):
                items.append(dict(id=row['id'], text=row['value'], expires_at=row['expires_at'], **origin(db, row)))
        return items


def repeated_feedback(store, limit=3):
    """只列可回查的独立工作。相同短评不证明故障，也不启动修订。"""
    with store.session() as db:
        db.execute('BEGIN')
        exclude = ''
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_package_candidates'").fetchone():
            exclude = """
            AND NOT EXISTS (SELECT 1 FROM skill_package_candidates c
                WHERE json_extract(c.inputs,'$.origin.task_id')=t.id
                AND json_extract(c.inputs,'$.origin.artifact_id')=a.id)
            """
        groups = db.execute('''SELECT min(t.id) first_task, max(t.id) last_task,
                count(DISTINCT t.id) total, max(e.note) latest
            FROM feedback_evidence e JOIN runtime_artifact_notes n ON n.id=e.note
            JOIN runtime_artifacts a ON a.id=n.artifact_id JOIN runtime_tasks t ON t.id=a.task_id
            WHERE e.kind='investigate' AND e.scope!='' AND t.session_deleted_at IS NULL
            AND t.session_archived=0 AND t.status='completed'
            AND NOT EXISTS (SELECT 1 FROM repair_runs r WHERE r.kind='runtime_harness'
                AND json_extract(r.trigger,'$.task_id')=t.id)
            ''' + exclude + '''
            GROUP BY e.scope,e.slot,e.setting HAVING count(DISTINCT t.id)>=2
            ORDER BY latest DESC LIMIT ?''', (limit,)).fetchall()
    return [dict(id=f"note:{row['latest']}", label='重复反馈', state='attention',
                 message=f"同一项目的 {row['total']} 项工作收到相同意见。请核对任务 #{row['first_task']} 和 "
                         f"#{row['last_task']} 的原稿与反馈，尚未自动修改。") for row in groups]

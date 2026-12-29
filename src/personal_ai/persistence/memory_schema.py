"""Append-only migrations for personal memory. Caller owns the transaction."""
from hashlib import sha256
import sqlite3

from .database import StateConflict


_BASELINE = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL, value TEXT NOT NULL,
    scope TEXT NOT NULL, kind TEXT NOT NULL,
    expires_at INTEGER, status TEXT NOT NULL,
    source_ticket INTEGER REFERENCES tickets(id),
    replaced_id INTEGER REFERENCES memories(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_memory_key
ON memories(scope, key) WHERE status='confirmed';
CREATE UNIQUE INDEX IF NOT EXISTS ticket_memory_candidate_undeleted
ON memories(source_ticket, scope, key, value)
WHERE source_ticket IS NOT NULL AND replaced_id IS NULL AND status!='deleted';
CREATE INDEX IF NOT EXISTS memory_by_scope ON memories(scope,status,id);
CREATE INDEX IF NOT EXISTS memory_by_parent ON memories(replaced_id);
CREATE TRIGGER IF NOT EXISTS end_memory_override AFTER UPDATE OF status ON memories
WHEN OLD.status='confirmed' AND NEW.status!='confirmed'
BEGIN
    UPDATE memories SET status='disabled' WHERE scope=OLD.scope AND status='confirmed'
        AND key='natural_override_'||OLD.id;
END;
DROP INDEX IF EXISTS ticket_memory_candidate;
CREATE TABLE IF NOT EXISTS memory_deletion_audit (
    id INTEGER PRIMARY KEY,
    memory_id INTEGER NOT NULL,
    key_digest TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    dependency_count INTEGER NOT NULL,
    deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""
_ADDITIONS = {
    'source_batch': 'ALTER TABLE memories ADD COLUMN source_batch INTEGER REFERENCES skill_observation_batches(id)',
    # Keep unknown dates unknown for memories created before timestamps were recorded.
    'recorded_at': 'ALTER TABLE memories ADD COLUMN recorded_at INTEGER',
}
_EXCLUSIONS = """CREATE TABLE IF NOT EXISTS memory_source_exclusions (
    memory_id INTEGER PRIMARY KEY, signature TEXT NOT NULL, through INTEGER NOT NULL CHECK(through>=0),
    ticket_through INTEGER NOT NULL CHECK(ticket_through>=0)
)"""
# Retention metadata is an additive compatibility extension, not a new memory-version
# gate: old clients can still open the database and the initializer repairs it in place.
_RETENTION_COLUMN = 'ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0'
_EVIDENCE = """CREATE TABLE IF NOT EXISTS memory_evidence (
    id INTEGER PRIMARY KEY,
    memory_id INTEGER NOT NULL REFERENCES memories(id),
    kind TEXT NOT NULL CHECK(kind='user_confirmation'),
    source_digest TEXT NOT NULL,
    recorded_at INTEGER NOT NULL,
    UNIQUE(memory_id, kind, source_digest)
);
CREATE INDEX IF NOT EXISTS memory_evidence_memory ON memory_evidence(memory_id, recorded_at);
"""
_CHECKSUMS = tuple(sha256(sql.encode()).hexdigest() for sql in
                  (_BASELINE, *_ADDITIONS.values(), _EXCLUSIONS))


def memory_version(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='memory_schema_versions'").fetchone():
        return 0
    rows = db.execute('SELECT version, checksum FROM memory_schema_versions ORDER BY version').fetchall()
    if len(rows) > len(_CHECKSUMS):
        raise StateConflict('这份记忆由更新版本的 Outpost 保存，请使用对应版本打开。')
    for number, row in enumerate(rows, 1):
        if tuple(row) != (number, _CHECKSUMS[number - 1]):
            raise StateConflict('记忆升级记录不匹配。请保留原始数据，检查版本和备份。')
    return len(rows)


def _apply_baseline(db):
    # executescript would commit the caller's transaction before the first statement.
    statement = ''
    for line in _BASELINE.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ''
    if statement.strip():
        raise StateConflict('记忆升级脚本不完整。')


def verify_memory_schema(db, version):
    columns = {row['name']: row['type'].upper() for row in db.execute('PRAGMA table_info(memories)')}
    expected = {'id', 'key', 'value', 'scope', 'kind', 'expires_at', 'status', 'source_ticket', 'replaced_id'}
    indexes = {row['name'] for row in db.execute('PRAGMA index_list(memories)') if row['unique'] and row['partial']}
    objects = {(row['type'], row['name']) for row in db.execute(
        "SELECT type,name FROM sqlite_schema WHERE tbl_name IN ('memories', 'memory_deletion_audit')")}
    if version >= 4 and {row['name'] for row in db.execute('PRAGMA table_info(memory_source_exclusions)')} != {
            'memory_id', 'signature', 'through', 'ticket_through'}:
        raise StateConflict('记忆来源排除记录与版本不匹配。请保留原件并检查备份。')
    typed_additions_ok = (version < 2 or columns.get('source_batch') == 'INTEGER') and \
        (version < 3 or columns.get('recorded_at') == 'INTEGER')
    if (not expected <= columns.keys()
            or not typed_additions_ok
            or not {'active_memory_key', 'ticket_memory_candidate_undeleted'} <= indexes
            or ('trigger', 'end_memory_override') not in objects
            or ('table', 'memory_deletion_audit') not in objects):
        raise StateConflict('记忆数据结构与版本不匹配。请保留原件并检查备份。')


def _ensure_retention_schema(db):
    columns = {row['name'] for row in db.execute('PRAGMA table_info(memories)')}
    if 'pinned' not in columns:
        db.execute(_RETENTION_COLUMN)
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='memory_evidence'").fetchone():
        statement = ''
        for line in _EVIDENCE.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ''


def initialize_memory_schema(db):
    version = memory_version(db)
    if version == len(_CHECKSUMS):
        verify_memory_schema(db, version)
        _ensure_retention_schema(db)
        # Earlier clients may have recreated the obsolete uniqueness constraint.
        if any(row['name'] == 'ticket_memory_candidate' for row in db.execute('PRAGMA index_list(memories)')):
            db.execute('DROP INDEX IF EXISTS ticket_memory_candidate')
        return
    db.execute('BEGIN IMMEDIATE')
    db.execute('''CREATE TABLE IF NOT EXISTS memory_schema_versions (
        version INTEGER PRIMARY KEY, checksum TEXT NOT NULL, result TEXT NOT NULL,
        applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
    version = memory_version(db)
    if version:
        verify_memory_schema(db, version)
    for number in range(version + 1, len(_CHECKSUMS) + 1):
        columns = {row['name'] for row in db.execute('PRAGMA table_info(memories)')}
        if number == 1:
            adopted = bool(columns)
            _apply_baseline(db)
        elif number == 4:
            adopted = bool(db.execute('PRAGMA table_info(memory_source_exclusions)').fetchone())
            db.execute(_EXCLUSIONS)
        else:
            name = list(_ADDITIONS)[number - 2]
            adopted = name in columns
            if not adopted:
                db.execute(_ADDITIONS[name])
        verify_memory_schema(db, number)
        db.execute('INSERT INTO memory_schema_versions(version,checksum,result) VALUES (?,?,?)',
                   (number, _CHECKSUMS[number - 1], 'adopted' if adopted else 'applied'))
    _ensure_retention_schema(db)

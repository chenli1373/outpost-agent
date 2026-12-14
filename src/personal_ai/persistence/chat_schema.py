"""Version the daily conversation and work tables in their upgrade transaction."""
from hashlib import sha256
import json
import sqlite3

from .database import StateConflict


_KEY = 'daily_schema_v1'


def _digest(db):
    rows = db.execute("""SELECT type,name,sql FROM sqlite_schema
        WHERE (tbl_name GLOB 'daily_*' OR tbl_name='proactive_chat_state')
        AND (type IN ('table','trigger') OR name IN ('daily_work_focus', 'daily_work_member_lookup',
            'saved_draft_message','daily_chat_message_session','daily_chat_updated'))
        ORDER BY type,name""")
    return sha256(json.dumps([tuple(row) for row in rows]).encode()).hexdigest()


def chat_version(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='settings'").fetchone():
        return 0
    rows = db.execute("SELECT key,value FROM settings WHERE key GLOB 'daily_schema_v[0-9]*'").fetchall()
    if not rows:
        return 0
    if len(rows) != 1 or rows[0][0] != _KEY:
        raise StateConflict('这份对话由更新版本的 Outpost 保存，请使用对应版本打开。')
    try:
        receipt = json.loads(rows[0][1])
    except (TypeError, ValueError):
        receipt = None
    if (not isinstance(receipt, dict) or receipt.get('result') not in ('adopted', 'applied')
            or receipt.get('checksum') != _digest(db)):
        raise StateConflict('对话和工作记录的结构与升级记录不符。请保留原件并检查备份。')
    return 1


def begin_upgrade(db, script):
    db.execute('BEGIN IMMEDIATE')
    if (db.execute('SELECT 1 FROM settings WHERE key=?', (_KEY,)).fetchone()
            and not db.execute("SELECT 1 FROM sqlite_schema WHERE name='daily_memory_recall'").fetchone()):
        # Only the derived recall ledger can be rebuilt. Check the original digest
        # before committing the repair and hide old replies with unknown provenance.
        start = script.index('CREATE TABLE IF NOT EXISTS daily_memory_recall (')
        db.execute(script[start:script.index(';', start)])
        db.execute('ALTER TABLE daily_memory_recall ADD COLUMN diagnostics TEXT')
        db.execute("""INSERT OR REPLACE INTO settings(key,value)
            SELECT 'legacy_recall_through',CAST(coalesce(max(id),0) AS TEXT) FROM daily_chat_messages""")
    if chat_version(db):
        return None
    existing = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='daily_chat_messages'").fetchone()
    # executescript would commit a pending transaction before running the first DDL.
    statement = ''
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ''
    if statement.strip():
        raise StateConflict('对话升级脚本不完整。')
    return 'adopted' if existing else 'applied'


def finish_upgrade(db, result):
    if not result:
        return
    for table, names in {
        'daily_chat_messages': 'id role source content created_at session_id image_count',
        'daily_memory_recall': 'message available selected memory_ids estimated_tokens diagnostics',
        'daily_chat_sessions': 'id archived model_selection',
        'daily_work_sources': 'owner origin through',
        'daily_work_items': 'owner number title state note revision origin',
        'daily_learning_exclusions': 'owner',
        'daily_dream_policy': 'owner identity idle',
        'daily_dream_queue': 'owner number stamp status updated',
        'daily_dream_versions': 'owner number version through facts created',
    }.items():
        if set(names.split()) - {row[1] for row in db.execute(f'PRAGMA table_info({table})')}:
            raise StateConflict('对话或工作的字段缺失，已取消升级。请保留原件并检查备份。')
    db.execute("""INSERT INTO settings(key,value) VALUES (?,json_object(
        'result',?, 'checksum',?, 'applied_at',CURRENT_TIMESTAMP))""", (_KEY, result, _digest(db)))

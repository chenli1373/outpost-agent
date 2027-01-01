"""Version the main conversation and work tables in their upgrade transaction."""
from hashlib import sha256
import json
import sqlite3

from .database import StateConflict


_VERSION = 12
_KEY = f'main_conversation_schema_v{_VERSION}'
_PREVIOUS = tuple(f'main_conversation_schema_v{i}' for i in range(1, _VERSION))
_V3_SESSION_SUFFIX = ', custom_title TEXT, work_thread INTEGER NOT NULL DEFAULT 0, thinking_level TEXT)'


def _digest(db, *, before_session_options=False):
    rows = db.execute("""SELECT type,name,sql FROM sqlite_schema
        WHERE (tbl_name GLOB 'main_*' OR tbl_name='proactive_chat_state')
        AND (type IN ('table','trigger') OR name IN ('main_work_focus', 'main_work_member_lookup',
            'saved_draft_message','main_conversation_message_session','main_conversation_updated'))
        ORDER BY type,name""")
    schema = []
    for kind, name, sql in rows:
        # One v3 release appended these three columns without renewing the receipt.
        # Reconstruct only that exact DDL suffix in memory; never rewrite user data.
        if before_session_options and kind == 'table' and name == 'main_conversation_sessions':
            if not sql.endswith(_V3_SESSION_SUFFIX):
                return None
            sql = sql.removesuffix(_V3_SESSION_SUFFIX) + ')'
        schema.append((kind, name, sql))
    return sha256(json.dumps(schema).encode()).hexdigest()


def chat_version(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='settings'").fetchone():
        return 0
    rows = db.execute("SELECT key,value FROM settings WHERE key GLOB 'main_conversation_schema_v[0-9]*'").fetchall()
    if not rows:
        return 0
    if len(rows) != 1 or rows[0][0] not in {_KEY, *_PREVIOUS}:
        raise StateConflict('这份对话由更新版本的 Outpost 保存，请使用对应版本打开。')
    try:
        receipt = json.loads(rows[0][1])
    except (TypeError, ValueError):
        receipt = None
    version = int(rows[0][0].rsplit('_v', 1)[1])
    if isinstance(receipt, dict) and receipt.get('result') in ('adopted', 'applied'):
        checksum = receipt.get('checksum')
        if checksum and (checksum == _digest(db) or
                         (version == 3 and checksum == _digest(db, before_session_options=True))):
            return version
    raise StateConflict('对话和工作记录的结构与升级记录不符。请保留原件并检查备份。')


# This is a deliberate breaking migration: old daily_* objects are renamed once
# and are never recreated as compatibility views. All subsequent code uses the
# main conversation vocabulary.
_LEGACY_TABLES = {
    'daily_chat_messages': 'main_conversation_messages',
    'daily_memory_recall': 'main_conversation_memory_recall',
    'daily_chat_generations': 'main_conversation_generations',
    'daily_chat_sessions': 'main_conversation_sessions',
    'daily_web_reads': 'main_conversation_web_reads',
    'daily_handoff_records': 'main_conversation_handoff_records',
    'main_work_items': 'main_work_items',
    'main_work_segments': 'main_work_segments',
    'main_work_members': 'main_work_members',
    'daily_shared_questions': 'main_shared_questions',
    'main_work_standalone': 'main_work_standalone',
    'main_work_refs': 'main_work_refs',
    'main_work_sources': 'main_work_sources',
    'main_work_index': 'main_work_index',
    'daily_question_answers': 'main_question_answers',
    'main_work_changes': 'main_work_changes',
    'daily_saved_drafts': 'main_saved_drafts',
    'main_work_drafts': 'main_work_drafts',
    'main_work_tasks': 'main_work_tasks',
    'daily_learning_exclusions': 'main_learning_exclusions',
    'daily_dream_policy': 'main_dream_policy',
    'daily_dream_queue': 'main_dream_queue',
    'daily_dream_versions': 'main_dream_versions',
}


def _migrate_legacy_names(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    for old, new in _LEGACY_TABLES.items():
        if old not in tables:
            continue
        if old == new:
            continue
        if new in tables:
            # Never silently choose one copy: a partially upgraded database
            # must be repaired with its owner rather than losing records.
            count = db.execute(f'SELECT COUNT(*) FROM {old}').fetchone()[0]
            if count:
                raise StateConflict(f'同时存在旧表和新表：{old}、{new}。请先备份并合并数据。')
            db.execute(f'DROP TABLE {old}')
            tables.remove(old)
            continue
        db.execute(f'ALTER TABLE {old} RENAME TO {new}')
        tables.remove(old)
        tables.add(new)
    # SQLite keeps explicitly named indexes after ALTER TABLE. Drop only the
    # old names; the new schema below recreates canonical names.
    for name in ('daily_work_focus', 'daily_work_member_lookup',
                 'daily_chat_message_session', 'daily_chat_updated'):
        db.execute(f'DROP INDEX IF EXISTS {name}')
    # Old receipts cannot validate a renamed schema; they are replaced by the
    # canonical main_conversation_schema_v1 receipt after the structure check.
    db.execute("DELETE FROM settings WHERE key GLOB 'daily_schema_v[0-9]*'")
    db.execute("INSERT OR REPLACE INTO settings(key,value) SELECT 'memory_sharing:main-conversation',value FROM settings WHERE key='memory_sharing:daily-chat'")
    db.execute("DELETE FROM settings WHERE key='memory_sharing:daily-chat'")
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='model_calls'").fetchone():
        db.execute("UPDATE model_calls SET kind='main_conversation' WHERE kind='daily_chat'")


def begin_upgrade(db, script):
    db.execute('BEGIN IMMEDIATE')
    _migrate_legacy_names(db)
    placeholders = ','.join('?' for _ in range(_VERSION))
    if db.execute(f'SELECT 1 FROM settings WHERE key IN ({placeholders})', (_KEY, *_PREVIOUS)).fetchone():
        # 只恢复可重建的派生表，随后仍验证原始结构指纹；不猜测成员、权限或历史归属。
        for name in ('main_conversation_memory_recall', 'main_work_index'):
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (name,)).fetchone():
                continue
            start = script.index(f'CREATE TABLE IF NOT EXISTS {name} (')
            db.execute(script[start:script.index(';', start)])
            db.execute("DELETE FROM settings WHERE key='memory_sweep'")
            if name == 'main_conversation_memory_recall':
                db.execute('ALTER TABLE main_conversation_memory_recall ADD COLUMN diagnostics TEXT')
                db.execute("""INSERT OR REPLACE INTO settings(key,value)
                    SELECT 'legacy_recall_through',CAST(coalesce(max(id),0) AS TEXT) FROM main_conversation_messages""")
    version = chat_version(db)
    if version == _VERSION:
        return None
    if version:
        # The original schema was verified above. Replace its receipt in the same transaction.
        db.execute('DELETE FROM settings WHERE key=?', (_PREVIOUS[version - 1],))
        if version in (3, 4, 5, 11):
            return 'adopted'
    db.execute('DROP TABLE IF EXISTS main_shared_questions')
    existing = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='main_conversation_messages'").fetchone()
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
        # Never commit unversioned DDL after validating an existing receipt.
        chat_version(db)
        return
    for table, names in {
        'proactive_chat_state': 'companion_revision last_user_at next_due_at',
        'main_conversation_generations': 'id source status message_id main_session_id proactive_session_id opportunity_id decision_reason review_at desktop_notice',
        'main_conversation_messages': 'id role source content created_at session_id image_count reference_names',
        'main_conversation_memory_recall': 'message available selected memory_ids estimated_tokens diagnostics',
        'main_conversation_sessions': 'id archived model_selection custom_title work_thread thinking_level',
        'main_work_sources': 'owner origin through',
        'main_work_items': 'owner number title state note revision origin',
        'main_learning_exclusions': 'owner',
        'main_dream_policy': 'owner identity idle',
        'main_dream_queue': 'owner number stamp status updated progress',
        'main_dream_versions': 'owner number version through facts created',
    }.items():
        if set(names.split()) - {row[1] for row in db.execute(f'PRAGMA table_info({table})')}:
            raise StateConflict('对话或工作的字段缺失，已取消升级。请保留原件并检查备份。')
    db.execute("""INSERT INTO settings(key,value) VALUES (?,json_object(
        'result',?, 'checksum',?, 'applied_at',CURRENT_TIMESTAMP))""", (_KEY, result, _digest(db)))

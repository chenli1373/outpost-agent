"""工作台同步水位。只记录变化序号；不缓存正文或将客户端版本用作授权。"""
from hashlib import sha256
import json
from uuid import uuid4


# 进程重启（包括离线恢复备份）后旧游标必须重新核对。
_EPOCH = uuid4().hex
_TASK_TABLES = ('runtime_tasks', 'runtime_permissions', 'runtime_events', 'runtime_sessions',
                'runtime_input_queue', 'runtime_attempts', 'runtime_task_steps', 'runtime_model_calls',
                'runtime_tool_calls', 'runtime_artifacts', 'runtime_delivery_attempts', 'runtime_project_sessions')
_VIEW_TABLES = ('main_conversation_sessions', 'main_conversation_messages', 'proactive_chat_sessions',
                'main_learning_exclusions', 'main_work_tasks', 'work_dispatch_operations',
                'work_dispatch_sequences', 'work_presentations', 'work_notice_state',
                'work_observation_controls', 'work_notification_preferences')
_RUNTIME_VIEW = ('runtime_messages', 'runtime_file_snapshots', 'runtime_script_snapshots')


def install(db, *, conversation=False):
    # 两个仓库的初始化顺序不固定。Main 表的触发器归对话 schema 升级事务管理。
    db.execute('''CREATE TABLE IF NOT EXISTS work_sync_clock (
        id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL)''')
    db.execute('INSERT OR IGNORE INTO work_sync_clock VALUES (1,0)')
    if conversation:
        db.execute('''CREATE INDEX IF NOT EXISTS work_observation_deadlines
            ON work_observation_controls(julianday(snoozed_until))''')
    else:
        db.execute('''CREATE INDEX IF NOT EXISTS work_visible_order ON runtime_tasks(updated_at DESC,id DESC)
            WHERE session_deleted_at IS NULL AND NOT session_archived''')
        db.execute('''CREATE TABLE IF NOT EXISTS work_sync_tasks (
            task INTEGER PRIMARY KEY REFERENCES runtime_tasks(id) ON DELETE CASCADE, sequence INTEGER NOT NULL)''')
        db.execute("""CREATE INDEX IF NOT EXISTS work_permission_deadlines ON runtime_permissions(julianday(expires_at))
            WHERE state='authorized'""")
    for table in (_VIEW_TABLES if conversation else _TASK_TABLES + _RUNTIME_VIEW):
        for action in ('INSERT', 'UPDATE', 'DELETE'):
            row = 'OLD' if action == 'DELETE' else 'NEW'
            task = 'id' if table == 'runtime_tasks' else 'task_id'
            stamp = ''
            if table in _TASK_TABLES and not (table == 'runtime_tasks' and action == 'DELETE'):
                stamp = f'''INSERT INTO work_sync_tasks(task,sequence)
                    SELECT id,(SELECT sequence FROM work_sync_clock WHERE id=1) FROM runtime_tasks
                    WHERE id={row}.{task} ON CONFLICT(task) DO UPDATE SET sequence=excluded.sequence;'''
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS work_sync_{table}_{action} AFTER {action} ON {table}
                BEGIN UPDATE work_sync_clock SET sequence=sequence+1 WHERE id=1; {stamp} END''')


def watermark(db, owner, statuses, query, limit):
    # 授权、稍后提醒会随时间失效，无写入也要使旧水位失效。索引只找下一个边界。
    row = db.execute("""SELECT sequence,
        (SELECT min(julianday(expires_at)) FROM runtime_permissions
         WHERE state='authorized' AND julianday(expires_at)>julianday('now')),
        (SELECT min(julianday(snoozed_until)) FROM work_observation_controls
         WHERE julianday(snoozed_until)>julianday('now')) FROM work_sync_clock WHERE id=1""").fetchone()
    scope = json.dumps([_EPOCH, owner, sorted(statuses), query, limit, *row[1:]])
    return f'{row[0]}:' + sha256(scope.encode()).hexdigest()

"""从已交办的任务查阅材料与交付记录，不读取用户文件。"""
import json
from pathlib import Path
import re

from . import deliveries, work_items

SCHEMA = '''
CREATE TABLE IF NOT EXISTS main_saved_drafts (
    message INTEGER REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    path TEXT PRIMARY KEY
);
CREATE INDEX IF NOT EXISTS saved_draft_message ON main_saved_drafts(message);
CREATE TABLE IF NOT EXISTS main_work_drafts (
    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    root INTEGER NOT NULL, base INTEGER, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS main_work_tasks (
    receipt INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    task INTEGER NOT NULL, input_id INTEGER
);
'''


def task_number(text):
    match = re.match(r'已交办后台任务 #(\d{1,18}) ', text)
    return int(match[1]) if match else None


def acceptance_events(db, owner, number):
    """Only use explicit receipts and the specific response approved for that input."""
    for row in _accepted_rows(db, owner, [number], 20):
        yield dict(message=row['id'], session=row['session_id'], recorded_at=row['created_at'], corrected=False,
                   task=row['task'], kind='正式验收', day=None, reason=None, event=row['event'], artifact=row['artifact'],
                   statement=f"任务 #{row['task']} 的成果 #{row['artifact']}（第 {row['version']} 版）已验收。")


def latest_acceptances(db, owner, numbers, *, history=None):
    latest = {}
    for row in _accepted_rows(db, owner, numbers, -1):
        if history is not None:
            history.append(row)
        latest.setdefault(row['work'], row)
    return latest


def preference_usage(db, receipts, inbox, project):
    """仅回查当前会话可见的已验收成果。快照不能证明模型采纳了要求。"""
    tasks = {row['task'] for row in receipts}
    items = db.execute("""SELECT t.id, p.value AS memory, a.id AS artifact
        FROM runtime_tasks t JOIN runtime_artifacts a ON a.task_id=t.id
        JOIN json_each(t.preference_ids) p
        WHERE t.id IN (SELECT value FROM json_each(?)) AND t.observation_scope=? AND t.project_digest=?
        AND t.mode='interactive' AND t.status='completed' AND t.session_deleted_at IS NULL
        AND t.memory_chars_used>0 AND a.kind='runtime_response'
        AND EXISTS (SELECT 1 FROM runtime_model_calls c WHERE c.task_id=t.id
                    AND c.session_id=a.session_id AND c.status='completed')""",
        (json.dumps(list(tasks)), str(inbox), project))
    snapshots = {}
    for row in items:
        snapshots.setdefault((row['id'], row['artifact']), []).append(row['memory'])
    latest = {}
    for row in receipts:
        for memory in snapshots.get((row['task'], row['artifact']), ()):
            latest.setdefault(memory, dict(task=row['task'], artifact=row['artifact']))
    return latest


def _accepted_rows(db, owner, numbers, limit):
    if not owner or not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
        return
    yield from db.execute("""WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
        SELECT coalesce(w.number,0) AS work,m.id,m.session_id,e.created_at,e.id AS event,a.id AS artifact,a.version,t.id AS task
        FROM scope JOIN main_conversation_messages m ON m.session_id=origin AND m.id<=through
        JOIN main_work_tasks link ON link.receipt=m.id
        LEFT JOIN main_work_members w ON w.message=m.id
        JOIN runtime_tasks t ON t.id=link.task AND t.session_deleted_at IS NULL
        JOIN runtime_events e ON e.task_id=t.id AND e.type='artifact_accepted'
        JOIN runtime_artifacts a ON a.task_id=t.id AND a.id=json_extract(e.detail,'$.artifact_id')
            AND a.kind='runtime_response' AND a.session_id=e.session_id
        JOIN runtime_messages reply ON reply.session_id=a.session_id
            AND a.content_ref='runtime-message://'||reply.id AND reply.role='assistant'
        WHERE m.source='work_receipt' AND coalesce(w.number,0) IN (SELECT value FROM json_each(?))
        AND NOT EXISTS (SELECT 1 FROM main_work_changes WHERE message=m.id AND owner=?)
        AND link.input_id=(SELECT max(id) FROM runtime_messages WHERE session_id=a.session_id
                           AND role='user' AND id<reply.id)
        ORDER BY e.id DESC LIMIT ?""", (owner, owner, json.dumps(numbers), owner, limit))


def outputs(db, owner):
    if not owner or not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
        return []
    rows = db.execute('''WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
        SELECT m.id,m.content,l.task FROM scope JOIN main_conversation_messages m ON m.session_id=origin AND m.id<=through
        LEFT JOIN main_work_tasks l ON l.receipt=m.id
        LEFT JOIN main_work_members w ON w.message=m.id
        LEFT JOIN main_work_changes c ON c.owner=? AND c.message=m.id
        WHERE m.source='work_receipt' AND c.message IS NULL AND coalesce(w.number,0)=? ORDER BY m.id DESC''',
        (owner, owner, owner, work_items.focus(db, owner)))
    tasks = {}
    for row in rows:
        if number := row['task'] or task_number(row['content']):
            tasks.setdefault(number, []).append(row['id'])
    if not tasks:
        return []
    ids = json.dumps(list(tasks))
    result = {row['id']: dict(row, receipts=tasks[row['id']], inputs=[], files=[]) for row in db.execute('''
        SELECT id,status FROM runtime_tasks WHERE session_deleted_at IS NULL AND id IN (SELECT value FROM json_each(?))''', (ids,))}
    if not result:
        return []
    ids = json.dumps(list(result))
    for row in db.execute('''SELECT s.task_id,m.id,i.names,json_array_length(m.attachments) AS images
            FROM runtime_sessions s JOIN runtime_messages m ON m.session_id=s.id
            LEFT JOIN runtime_input_materials i ON i.input_id=m.id
            WHERE s.task_id IN (SELECT value FROM json_each(?)) AND m.role='user'
            AND (i.names IS NOT NULL OR m.attachments!='[]') ORDER BY m.id''', (ids,)):
        result[row['task_id']]['inputs'].append(dict(id=row['id'], names=json.loads(row['names'] or '[]'), images=row['images']))
    states = deliveries.archive_states(db, list(result))
    for (task, _), (_, failure) in states.items():
        if failure is not None:
            result[task]['delivery_issue'] = True
    for row in db.execute("""SELECT DISTINCT task_id FROM runtime_events WHERE type='artifact_capture_failed'
            AND task_id IN (SELECT value FROM json_each(?))""", (ids,)):
        result[row['task_id']]['capture_issue'] = True
    series = {}
    for row in db.execute('''SELECT a.task_id,a.id,a.kind,r.base,f.path AS source,f.sha256,
            json_extract(p.preview,'$.before_sha256') AS original,json_extract(e.detail,'$.path') AS path
            FROM runtime_events e JOIN runtime_artifacts a ON a.id=json_extract(e.detail,'$.artifact_id') AND a.task_id=e.task_id
            LEFT JOIN runtime_file_snapshots f ON f.artifact_id=a.id
            LEFT JOIN runtime_file_revisions r ON r.result=a.id
            LEFT JOIN runtime_edit_previews p ON p.tool_record_id=f.tool_record_id
            WHERE e.type='project_artifact_archived' AND (a.kind IN ('runtime_file','runtime_script_bundle') OR r.base IS NOT NULL)
            AND e.task_id IN (SELECT value FROM json_each(?)) ORDER BY a.id,e.id''', (ids,)):
        if states[row['task_id'], row['id']][0] in ('saved', 'separate'):
            files = result[row['task_id']]['files']
            if files and files[-1]['id'] == row['id']:
                files.pop()
            files.append(dict(id=row['id'], path=row['path'], name=Path(row['path']).name, kind=row['kind'],
                              source=row['source'], parent=row['base'], sha256=row['sha256'], original=row['original']))
    for task in result.values():
        known = {}
        for file in task['files']:
            parent = known.get(file.pop('parent'))
            source = file.pop('source') or file['path']
            key = (task['id'], source) if not parent else parent[0]
            versions, hashes = series.setdefault(key, ([], {}))
            base = hashes.get(file.pop('original'))
            if parent:
                file['name'] = parent[1]['name']
                base = parent[1]['version']
            file.update(version=len(versions)+1, base=base, latest=True,
                        root=versions[0]['id'] if versions else file['id'])
            if versions:
                versions[-1]['latest'] = False
            versions.append(file)
            known[file['id']] = key, file
            if digest := file.pop('sha256'):
                hashes[digest] = file['version']
    return [result[number] for number in tasks if number in result]


def drafts(db, owner, *, message=None):
    if not owner:
        return []
    rows = db.execute('''WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
        SELECT m.id,d.root,d.base,d.version,CASE WHEN m.id=? THEN m.content ELSE substr(m.content,1,128) END AS content,
            (SELECT path FROM main_saved_drafts s WHERE s.message=m.id ORDER BY rowid DESC LIMIT 1) AS saved
        FROM scope JOIN main_conversation_messages m ON m.session_id=origin AND m.id<=through
        JOIN main_work_drafts d ON d.message=m.id
        LEFT JOIN main_work_members w ON w.message=m.id
        LEFT JOIN main_work_changes c ON c.owner=? AND c.message=m.id
        WHERE c.message IS NULL AND coalesce(w.number,0)=? AND (? IS NULL OR m.id=?) ORDER BY m.id''',
        (owner, owner, message, owner, work_items.focus(db, owner), message, message))
    result = []
    for row in rows:
        item = dict(row)
        text = item.pop('content')
        item['title'] = ' '.join(text.strip('# *\n').split())[:40]
        if message is not None:
            item['content'] = text
        result.append(item)
    return result


def output_events(db, owner, number):
    """草稿和文件交付只投影来源编号；都不是用户验收。"""
    if not owner:
        return
    scope = '''WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)'''
    messages = '''FROM scope JOIN main_conversation_messages m ON m.session_id=origin AND m.id<=through
        LEFT JOIN main_work_members w ON w.message=m.id'''
    visible = '''WHERE coalesce(w.number,0)=? AND NOT EXISTS (
        SELECT 1 FROM main_work_changes WHERE message=m.id AND owner=?)'''
    params = owner, owner, number, owner
    for row in db.execute(f'''{scope} SELECT m.id,m.session_id,m.created_at,d.version {messages}
        JOIN main_work_drafts d ON d.message=m.id {visible} AND m.source='reply'
        ORDER BY m.id DESC LIMIT 20''', params):
        yield dict(message=row['id'], session=row['session_id'], recorded_at=row['created_at'], corrected=False,
                   kind='对话草稿', day=None, reason=None, statement=f"生成第 {row['version']} 版草稿。")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
        return
    # 归档事件可能在下一轮才写入。通过实际写文件的工具调用反查原模型输入，而非按时间猜测。
    rows = db.execute(f'''{scope} SELECT m.id,m.session_id,l.task,a.id AS artifact,e.id AS archive,e.created_at
        {messages} JOIN main_work_tasks l ON l.receipt=m.id
        JOIN runtime_tasks t ON t.id=l.task AND t.session_deleted_at IS NULL
        JOIN runtime_events u ON u.task_id=l.task AND u.type='user_message'
            AND json_extract(u.detail,'$.input_id')=l.input_id
        JOIN runtime_model_calls c ON c.input_event_id=u.id AND c.session_id=u.session_id AND c.task_id=t.id
        JOIN runtime_tool_calls tool ON tool.model_call_id=c.id AND tool.task_id=t.id AND tool.session_id=c.session_id AND tool.status='ok'
        JOIN runtime_file_snapshots f ON f.tool_record_id=tool.id
        JOIN runtime_artifacts a ON a.id=f.artifact_id AND a.task_id=t.id AND a.session_id=c.session_id
        JOIN runtime_events e ON e.task_id=t.id AND e.type='project_artifact_archived'
            AND json_extract(e.detail,'$.artifact_id')=a.id
        {visible} AND m.source='work_receipt' AND a.status IN ('ready','accepted')
            AND NOT EXISTS (SELECT 1 FROM runtime_events x WHERE x.task_id=t.id AND x.type='material_scope_reset' AND x.id>u.id)
        ORDER BY e.id DESC,m.id DESC''', params).fetchall()
    if not rows:
        return
    states = deliveries.archive_states(db, list({row['task'] for row in rows}))
    seen = set()
    for row in rows:
        key = row['task'], row['artifact']
        if key in seen or states.get(key, (None,))[0] not in ('saved', 'separate'):
            continue
        seen.add(key)
        yield dict(message=row['id'], session=row['session_id'], recorded_at=row['created_at'], corrected=False,
                   task=row['task'], kind='文件交付', day=None, reason=None, archive=row['archive'], artifact=row['artifact'],
                   statement=f"任务 #{row['task']} 的文件成果 #{row['artifact']} 已归档。")
        if len(seen) == 20:
            break

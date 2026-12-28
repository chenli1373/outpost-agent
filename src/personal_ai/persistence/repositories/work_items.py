"""总会话内的工作焦点。状态按接续线保存，原消息归属随消息冻结。"""
import json
import re
from typing import NamedTuple

from ...domain.work_dialogue import title_key
from ..database import StateConflict

SCHEMA = '''
CREATE TABLE IF NOT EXISTS main_work_items (
    owner INTEGER REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
    number INTEGER NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL,
    note TEXT NOT NULL, revision INTEGER NOT NULL,
    origin INTEGER REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
    PRIMARY KEY(owner,number)
);
CREATE UNIQUE INDEX IF NOT EXISTS main_work_focus ON main_work_items(owner) WHERE state='当前';
CREATE TABLE IF NOT EXISTS main_work_segments (
    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    start INTEGER NOT NULL CHECK(start>0)
);
CREATE TABLE IF NOT EXISTS main_work_members (
    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    number INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS main_work_standalone (
    owner INTEGER, number INTEGER, PRIMARY KEY(owner,number),
    FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS main_work_refs (
    owner INTEGER, number INTEGER, message INTEGER REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    PRIMARY KEY(owner,number,message),
    FOREIGN KEY(owner,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS main_work_member_lookup ON main_work_members(number,message);
'''
STATES = {'hold': '搁置', 'wait': '等待条件', 'review': '等待验收', 'finish': '已完成',
          'cancel_item': '已取消', 'focus': '当前', 'start': '当前', 'undo_finish': '当前'}
CLOSED = ('已完成', '已取消', '已结束', '已归档')
ACTIONS = {*STATES, 'overview', 'archives', 'inspect_item'}


def execution_states(db, owner):
    """按真实受理关系读取执行状态；历史交接没有本会话回执，不跟随实时变化。"""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='runtime_tasks'").fetchone():
        return {}
    rows = db.execute("""SELECT DISTINCT i.number,t.id,t.status,t.session_archived,
            EXISTS(SELECT 1 FROM runtime_input_queue q WHERE q.task_id=t.id AND q.status='queued') AS pending
        FROM main_work_items i JOIN work_identities k ON k.origin=i.origin AND k.number=i.number AND k.automatic=1
        JOIN main_work_members w ON w.number=i.number
        JOIN main_conversation_messages m ON m.session_id=i.owner AND m.id=w.message
        JOIN main_work_tasks l ON l.receipt=m.id
        JOIN runtime_tasks t ON t.id=l.task AND t.mode='interactive' AND t.session_deleted_at IS NULL
        WHERE i.owner=? AND i.state='进行中'""", (owner,))
    states = {}
    for row in rows:
        state = row['status']
        if row['session_archived']:
            state = 'archived'
        elif state == 'completed' and row['pending']:
            state = 'queued'
        states.setdefault(row['number'], {})[row['id']] = state
    return states


_ENDED = {'completed': '已完成', 'cancelled': '已取消', 'archived': '已归档'}


def execution_state(tasks):
    """这里的完成只表示执行结束，用户验收仍取决于独立的验收记录。"""
    states = set(tasks.values())
    live = states.difference(_ENDED)
    if not live:
        return _ENDED[next(iter(states))] if len(states) == 1 else '已结束'
    if 'running' in live:
        return '进行中'
    if 'queued' in live:
        return '已排队'
    if live == {'paused'}:
        return '已暂停'
    if live == {'awaiting_user'}:
        return '等待条件'
    return '受阻' if live == {'blocked'} else '需要处理'


def listing(db, owner, *, archived=False, limit=-1, explicit_only=False):
    if limit == 0:
        return []
    states = {} if explicit_only else execution_states(db, owner)
    items = []
    for row in db.execute('''SELECT number,title,state,note FROM main_work_items
        WHERE owner=? AND (NOT ? OR state='当前' OR NOT EXISTS (SELECT 1 FROM work_identities k
            WHERE k.origin=main_work_items.origin AND k.number=main_work_items.number AND k.automatic=1))
        ORDER BY state='当前' DESC,revision DESC''', (owner, explicit_only)):
        item = dict(row)
        if tasks := states.get(row['number']):
            item['state'] = execution_state(tasks)
        if (item['state'] in CLOSED) == archived:
            items.append(item)
            if len(items) == limit:
                break
    return items


class InactiveContext(NamedTuple):
    numbers: frozenset[int] = frozenset()
    messages: frozenset[int] = frozenset()


def inactive_context(db, owner, *, named_task=None):
    """只过滤默认会话上下文。主动查阅原文、明确指定任务、固定资料不受此处裁剪。"""
    inactive = {row[0] for row in db.execute('SELECT number,state FROM main_work_items WHERE owner=?', (owner,))
                if row[1] in CLOSED or row[1] in ('搁置', '已暂停')}
    finished = set()
    for number, tasks in execution_states(db, owner).items():
        quiet = {task for task, state in tasks.items() if state in _ENDED or state == 'paused'}
        if quiet == tasks.keys() and named_task not in tasks:
            inactive.add(number)
        else:
            # 同一项目还有未完成任务时，保留共同讨论和依赖，仅移除已结束分项的指令和回执。
            finished.update(quiet - {named_task})
    messages = set()
    if finished:
        for row in db.execute('''SELECT o.origin,o.receipt FROM main_work_tasks l
            JOIN work_dispatch_operations o ON o.receipt=l.receipt
            JOIN main_conversation_messages m ON m.id=l.receipt
            WHERE m.session_id=? AND l.task IN (SELECT value FROM json_each(?))''',
            (owner, json.dumps(sorted(finished)))):
            messages.update(row)
    return InactiveContext(frozenset(inactive), frozenset(messages))


def freeze(db, source, owner):
    states = execution_states(db, source)
    db.execute('''INSERT INTO main_work_items SELECT ?,number,title,state,note,revision,origin
        FROM main_work_items WHERE owner=?''', (owner, source))
    db.executemany('UPDATE main_work_items SET state=? WHERE owner=? AND number=?',
                   [(execution_state(tasks), owner, number) for number, tasks in states.items()])


def focus(db, owner):
    row = db.execute("SELECT number FROM main_work_items WHERE owner=? AND state='当前'", (owner,)).fetchone()
    return row[0] if row else 0


def next_number(db):
    return db.execute('''SELECT 1+max(coalesce((SELECT max(number) FROM main_work_items),0),
        coalesce((SELECT max(number) FROM main_work_members),0))''').fetchone()[0]


def update(db, owner, action, text='', number=None):
    title, _, note = text.partition('\n')
    title = title.strip()
    if action == 'start':
        if not title or len(title) > 64:
            raise StateConflict('请给工作起个简短的名字，例如“新工作：春游安排”。')
        if db.execute('SELECT 1 FROM main_work_items WHERE owner=? AND title=?', (owner, title)).fetchone():
            raise StateConflict('已有同名工作。可以说“切回' + title + '”，或换个名字。')
        # 已删除来源留下的消息编号也不能分配给其他工作。
        number = next_number(db)
        db.execute("INSERT INTO main_work_items VALUES (?,?,?,'进行中','',0,?)", (owner, number, title, owner))
        db.execute('INSERT INTO work_identities(origin,number,automatic) VALUES (?,?,0)', (owner, number))
    else:
        if action == 'undo_finish':
            candidates = listing(db, owner, archived=True, limit=1)
        elif title or number:
            item = _resolve(db, owner, f'#{number}' if number else title)
            candidates = [item] if item else []
        else:
            candidates = [row for row in listing(db, owner, limit=1) if row['state'] == '当前']
        if len(candidates) != 1:
            raise StateConflict('请指定一项工作。可以说“查看工作清单”或“查看归档”，再用名称或编号选择。')
        item = candidates[0]
        if tasks := execution_states(db, owner).get(item['number']):
            item = dict(item, state=execution_state(tasks))
        if action == 'inspect_item':
            return item
        if item['state'] in CLOSED and action not in ('focus', 'undo_finish'):
            raise StateConflict('这项工作已经归档。需要继续时请说“重新打开' + item['title'] + '”。')
        number, title = item['number'], item['title']
    if action in ('finish', 'cancel_item', 'hold', 'wait', 'review'):
        db.execute('DELETE FROM main_work_standalone WHERE owner=? AND number=?', (owner, number))
    state = STATES[action]
    if state == '当前':
        db.execute("UPDATE main_work_items SET state='进行中' WHERE owner=? AND state='当前'", (owner,))
    db.execute('''UPDATE main_work_items SET state=?,note=?,revision=(
        SELECT coalesce(max(revision),0)+1 FROM main_work_items WHERE owner=?) WHERE owner=? AND number=?''',
               (state, note[:160], owner, owner, number))
    return dict(number=number, title=title, state=state, note=note[:160])


def _resolve(db, owner, title, *, exact=False):
    key = title_key(title)
    if not key:
        return None
    if re.fullmatch(r'#[1-9]\d{0,17}', key):
        return db.execute('SELECT * FROM main_work_items WHERE owner=? AND number=?', (owner, int(key[1:]))).fetchone()
    matches = []
    for item in db.execute('SELECT * FROM main_work_items WHERE owner=?', (owner,)):
        name = title_key(item['title'])
        if name == key or (not exact and len(key) >= 2 and key in name):
            matches.append(item)
    matches = [item for item in matches if item['title'] == title] or [
        item for item in matches if title_key(item['title']) == key] or matches
    if len(matches) > 1:
        labels = '、'.join(f"#{item['number']} {item['title']}" for item in matches[:5])
        raise StateConflict(f'你想继续哪一项？{labels}。请把名称换成完整名称或编号，工作状态保持不变。')
    return matches[0] if matches else None


def archive_accepted(db, owner):
    """仅独立交办、只有一次请求且最新产物已正式验收的事项可自动结束。"""
    if not owner or not db.execute('SELECT 1 FROM main_work_standalone WHERE owner=?', (owner,)).fetchone():
        return
    rows = db.execute('''WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
        SELECT i.number, max(m.content) FILTER(WHERE m.role='user') AS request,
            max(m.content) FILTER(WHERE m.source='work_receipt') AS receipt, max(link.task) AS linked
        FROM main_work_standalone i JOIN main_work_members w ON w.number=i.number
        JOIN main_conversation_messages m ON m.id=w.message JOIN scope s ON s.origin=m.session_id AND m.id<=s.through
        LEFT JOIN main_work_changes c ON c.owner=i.owner AND c.message=m.id
        LEFT JOIN main_work_tasks link ON link.receipt=m.id
        WHERE i.owner=?
        GROUP BY i.number HAVING count(*)=2 AND count(c.message)=0 AND receipt IS NOT NULL''', (owner, owner, owner))
    for row in rows.fetchall():
        task_id = row['linked']
        if not task_id or not row['request']:
            continue
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
            return
        if db.execute('''SELECT 1 FROM runtime_tasks t JOIN runtime_events e ON e.task_id=t.id
            WHERE t.id=? AND t.status='completed' AND t.session_deleted_at IS NULL AND e.type='artifact_accepted'
            AND json_extract(e.detail,'$.artifact_id')=(SELECT max(id) FROM runtime_artifacts
                WHERE task_id=t.id AND kind='runtime_response')''', (task_id,)).fetchone():
            update(db, owner, 'finish', number=row['number'])

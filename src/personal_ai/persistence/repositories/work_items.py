"""总会话内的工作焦点。状态按接续线保存，原消息归属随消息冻结。"""
import re

from ..database import StateConflict

SCHEMA = '''
CREATE TABLE IF NOT EXISTS daily_work_items (
    owner INTEGER REFERENCES daily_chat_sessions(id) ON DELETE CASCADE,
    number INTEGER NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL,
    note TEXT NOT NULL, revision INTEGER NOT NULL,
    origin INTEGER REFERENCES daily_chat_sessions(id) ON DELETE CASCADE,
    PRIMARY KEY(owner,number)
);
CREATE UNIQUE INDEX IF NOT EXISTS daily_work_focus ON daily_work_items(owner) WHERE state='当前';
CREATE TABLE IF NOT EXISTS daily_work_members (
    message INTEGER PRIMARY KEY REFERENCES daily_chat_messages(id) ON DELETE CASCADE,
    number INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_work_standalone (
    owner INTEGER, number INTEGER, PRIMARY KEY(owner,number),
    FOREIGN KEY(owner,number) REFERENCES daily_work_items(owner,number) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS daily_work_refs (
    owner INTEGER, number INTEGER, message INTEGER REFERENCES daily_chat_messages(id) ON DELETE CASCADE,
    PRIMARY KEY(owner,number,message),
    FOREIGN KEY(owner,number) REFERENCES daily_work_items(owner,number) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS daily_work_member_lookup ON daily_work_members(number,message);
'''
STATES = {'hold': '搁置', 'wait': '等待条件', 'review': '等待验收', 'finish': '已完成',
          'cancel_item': '已取消', 'focus': '当前', 'start': '当前', 'undo_finish': '当前'}
CLOSED = ('已完成', '已取消')
ACTIONS = {*STATES, 'overview', 'archives', 'inspect_item'}


def listing(db, owner, *, archived=False, limit=-1):
    return [dict(row) for row in db.execute('''SELECT number,title,state,note FROM daily_work_items
        WHERE owner=? AND (state IN ('已完成','已取消'))=?
        ORDER BY state='当前' DESC,revision DESC LIMIT ?''', (owner, archived, limit))]


def focus(db, owner):
    row = db.execute("SELECT number FROM daily_work_items WHERE owner=? AND state='当前'", (owner,)).fetchone()
    return row[0] if row else 0


def update(db, owner, action, text='', number=None):
    title, _, note = text.partition('\n')
    title = title.strip()
    if action == 'start':
        if not title or len(title) > 64:
            raise StateConflict('请给工作起个简短的名字，例如“新工作：春游安排”。')
        if db.execute('SELECT 1 FROM daily_work_items WHERE owner=? AND title=?', (owner, title)).fetchone():
            raise StateConflict('已有同名工作。可以说“切回' + title + '”，或换个名字。')
        # 已删除来源留下的消息编号也不能分配给其他工作。
        number = db.execute('''SELECT 1+max(coalesce((SELECT max(number) FROM daily_work_items WHERE owner=?),0),
            coalesce((SELECT max(number) FROM daily_work_members),0))''', (owner,)).fetchone()[0]
        db.execute("INSERT INTO daily_work_items VALUES (?,?,?,'进行中','',0,?)", (owner, number, title, owner))
    else:
        if action == 'undo_finish':
            candidates = listing(db, owner, archived=True, limit=1)
        elif title or number:
            candidates = [dict(row) for row in db.execute('''SELECT * FROM daily_work_items
                WHERE owner=? AND (number=? OR (? IS NULL AND instr(title,?)>0))''', (owner, number, number, title))]
            candidates = [row for row in candidates if row['title'] == title] or candidates
        else:
            candidates = [row for row in listing(db, owner, limit=1) if row['state'] == '当前']
        if len(candidates) != 1:
            raise StateConflict('请指定一项工作。可以说“查看工作清单”或“查看归档”，再用名称或编号选择。')
        item = candidates[0]
        if action == 'inspect_item':
            return item
        if item['state'] in CLOSED and action not in ('focus', 'undo_finish'):
            raise StateConflict('这项工作已经归档。需要继续时请说“重新打开' + item['title'] + '”。')
        number, title = item['number'], item['title']
    if action in ('finish', 'cancel_item', 'hold', 'wait', 'review'):
        db.execute('DELETE FROM daily_work_standalone WHERE owner=? AND number=?', (owner, number))
    state = STATES[action]
    if state == '当前':
        db.execute("UPDATE daily_work_items SET state='进行中' WHERE owner=? AND state='当前'", (owner,))
    db.execute('''UPDATE daily_work_items SET state=?,note=?,revision=(
        SELECT coalesce(max(revision),0)+1 FROM daily_work_items WHERE owner=?) WHERE owner=? AND number=?''',
               (state, note[:160], owner, owner, number))
    return dict(number=number, title=title, state=state, note=note[:160])


def attach(db, owner, message, role, text):
    # 只在用户明确划分主题时自动分组，助手输出不能改变焦点或结项。
    if role == 'user':
        archive_accepted(db, owner)
        match = re.match(r'^(?:我们)?(?:独立任务[：:]|新工作[：:]|另一个任务[：:]|(?:先|另外|现在|接下来)(?:讨论|聊聊|说说|谈谈|处理|准备))\s*([^，,。！？：:\n]{1,48})(?:[，,。：:]|$)', text)
        switch = re.match(r'^(?:我们)?(?:切回|回到|继续讨论|接着聊)([^，,。！？：:\n]{1,48})(?:[，,。：:]|$)', text)
        if (not match and not switch and not focus(db, owner)
                and not db.execute('SELECT 1 FROM daily_work_sources WHERE owner=?', (owner,)).fetchone()
                and not db.execute('SELECT 1 FROM daily_chat_messages WHERE session_id=? AND id<?',
                                   (owner, message)).fetchone()):
            match = re.match(r'^(?:请|麻烦)?(?:帮我|替我|给我)((?:整理|准备|写|制作|修改|安排|规划|分析|调查|核对)[^，,。！？：:\n]{1,30})(?:[，,。：:]|$)', text)
        if match or switch:
            title = (match or switch)[1].strip()
            row = db.execute('SELECT number,state FROM daily_work_items WHERE owner=? AND title=?', (owner, title)).fetchone()
            if row and (switch or row['state'] not in CLOSED):
                update(db, owner, 'focus', number=row[0])
            elif not row and match and title:
                created = update(db, owner, 'start', title)
                if text.startswith(('独立任务：', '独立任务:')):
                    db.execute('INSERT INTO daily_work_standalone VALUES (?,?)', (owner, created['number']))
    if number := focus(db, owner):
        db.execute('INSERT INTO daily_work_members VALUES (?,?)', (message, number))


def archive_accepted(db, owner):
    """仅独立交办、只有一次请求且最新产物已正式验收的事项可自动结束。"""
    if not owner or not db.execute('SELECT 1 FROM daily_work_standalone WHERE owner=?', (owner,)).fetchone():
        return
    rows = db.execute('''WITH scope(origin,through) AS (
        SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM daily_work_sources WHERE owner=?)
        SELECT i.number, max(m.content) FILTER(WHERE m.role='user') AS request,
            max(m.content) FILTER(WHERE m.source='work_receipt') AS receipt
        FROM daily_work_standalone i JOIN daily_work_members w ON w.number=i.number
        JOIN daily_chat_messages m ON m.id=w.message JOIN scope s ON s.origin=m.session_id AND m.id<=s.through
        LEFT JOIN daily_work_changes c ON c.owner=i.owner AND c.message=m.id
        WHERE i.owner=?
        GROUP BY i.number HAVING count(*)=2 AND count(c.message)=0 AND receipt IS NOT NULL''', (owner, owner, owner))
    for row in rows.fetchall():
        match = re.match(r'已交办后台任务 #(\d+) ', row['receipt'])
        if not match or not row['request']:
            continue
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
            return
        if db.execute('''SELECT 1 FROM runtime_tasks t JOIN runtime_events e ON e.task_id=t.id
            WHERE t.id=? AND t.status='completed' AND t.session_deleted_at IS NULL AND e.type='artifact_accepted'
            AND json_extract(e.detail,'$.artifact_id')=(SELECT max(id) FROM runtime_artifacts
                WHERE task_id=t.id AND kind='runtime_response')''', (int(match[1]),)).fetchone():
            update(db, owner, 'finish', number=row['number'])

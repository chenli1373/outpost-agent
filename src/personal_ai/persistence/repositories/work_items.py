"""总会话内的工作焦点。状态按接续线保存，原消息归属随消息冻结。"""
from hashlib import sha256
import re

from ...domain.work_dialogue import new_topic, parse_turn, recall_target, title_key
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
CREATE TABLE IF NOT EXISTS main_shared_questions (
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
CLOSED = ('已完成', '已取消')
ACTIONS = {*STATES, 'overview', 'archives', 'inspect_item'}


def listing(db, owner, *, archived=False, limit=-1):
    return [dict(row) for row in db.execute('''SELECT number,title,state,note FROM main_work_items
        WHERE owner=? AND (state IN ('已完成','已取消'))=?
        ORDER BY state='当前' DESC,revision DESC LIMIT ?''', (owner, archived, limit))]


def focus(db, owner):
    row = db.execute("SELECT number FROM main_work_items WHERE owner=? AND state='当前'", (owner,)).fetchone()
    return row[0] if row else 0


def update(db, owner, action, text='', number=None):
    title, _, note = text.partition('\n')
    title = title.strip()
    if action == 'start':
        if not title or len(title) > 64:
            raise StateConflict('请给工作起个简短的名字，例如“新工作：春游安排”。')
        if db.execute('SELECT 1 FROM main_work_items WHERE owner=? AND title=?', (owner, title)).fetchone():
            raise StateConflict('已有同名工作。可以说“切回' + title + '”，或换个名字。')
        # 已删除来源留下的消息编号也不能分配给其他工作。
        number = db.execute('''SELECT 1+max(coalesce((SELECT max(number) FROM main_work_items WHERE owner=?),0),
            coalesce((SELECT max(number) FROM main_work_members),0))''', (owner,)).fetchone()[0]
        db.execute("INSERT INTO main_work_items VALUES (?,?,?,'进行中','',0,?)", (owner, number, title, owner))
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


def transition(db, owner, turn):
    """跟状态变更和消息写入共用事务。不能确定目标时，两项工作均保持原样。"""
    changed = []
    current = focus(db, owner)
    if turn.previous:
        previous = _resolve(db, owner, turn.previous, exact=turn.action in ('finish', 'cancel_item'))
        if not previous or previous['number'] != current:
            raise StateConflict('前半句没有对应到当前工作。请说“查看工作清单”核对名称。')
    target = _resolve(db, owner, turn.target, exact=turn.mode == 'start') if turn.target else None
    if turn.mode == 'known' and not target:
        return []
    if turn.mode == 'resume' and not target:
        raise StateConflict(f'没找到“{turn.target}”。可以说“查看工作清单”或“查看归档”，再用完整名称切回。')
    if target and turn.action and current == target['number']:
        raise StateConflict('两处说的是同一项工作。请说明要继续还是暂时放下。')
    if target and target['state'] in CLOSED and turn.mode == 'start':
        raise StateConflict('同名工作已经归档。可以说“重新打开工作名”，或给新工作换个名字。')
    if turn.action:
        changed.append(update(db, owner, turn.action, '\n' + turn.reason))
    if target and target['number'] == current:
        return changed
    if target:
        changed.append(update(db, owner, 'focus', number=target['number']))
    elif turn.target:
        changed.append(update(db, owner, 'start', turn.target))
    return changed


def should_attach_to_work(text, *, selection=None, answer_to=None):
    """Only explicit work continuity becomes a work member.

    The main conversation remains usable while a work is active. A greeting,
    mood update, or unrelated question must not silently enter the old work's
    context merely because it shares the same front-end conversation.
    """
    if selection is not None or answer_to is not None:
        return True
    if new_topic(text) or recall_target(text) not in (None, ''):
        return True
    turn = parse_turn(text)
    if turn and (turn.action or turn.has_request):
        return True
    return bool(re.search(
        r'(?:开始|执行|交办|落实|实施|做完|修改|补充|重试|恢复|暂停|取消|验收|交付|继续(?:修改|做)|接着(?:修改|做))',
        text)) and not re.search(r'(?:怎么做|如何做|先讨论|只是讨论|不要执行|不做)', text)


def attach(db, owner, message, role, text, selection=None):
    # 只在用户明确划分主题时自动分组，助手输出不能改变焦点或结项。
    changed = []
    if role == 'user':
        archive_accepted(db, owner)
        turn = parse_turn(text)
        if selection:
            changed = select_recall(db, owner, text, selection)
        elif title := new_topic(text):
            changed = [update(db, owner, 'start', title)]
        elif turn and turn.has_request:
            changed = transition(db, owner, turn)
            if turn.offset:
                db.execute('INSERT INTO main_work_segments VALUES (?,?)', (message, turn.offset))
        else:
            _start_topic(db, owner, message, text)
    if number := focus(db, owner):
        if should_attach_to_work(text):
            db.execute('INSERT INTO main_work_members VALUES (?,?)', (message, number))
    return changed


def _start_topic(db, owner, message, text):
    # 讨论、方案比较和“先不写代码”是主会话里的普通交流，不应因为
    # 出现“讨论/规划”就自动创建持久工作。只有明确交办或执行时才建项。
    if (re.search(r'(?:讨论|聊聊|说说|方案|想法)', text)
            and not re.search(r'(?:开始|执行|交办|做成|生成|写出|修改|落地|实施|安排任务)', text)
            and re.search(r'(?:不写|不改|先不|只是|先讨论|仅讨论)', text)):
        return
    match = re.match(r'^(?:我们)?(?:独立任务[：:]|新工作[：:]|另一个任务[：:]|(?:先|另外|现在|接下来)(?:讨论|聊聊|说说|谈谈|处理|准备))\s*([^，,。！？：:\n]{1,48})(?:[，,。：:]|$)', text)
    switch = re.match(r'^(?:我们)?(?:切回|回到|继续讨论|接着聊)([^，,。！？：:\n]{1,48})(?:[，,。：:]|$)', text)
    if (not match and not switch and not focus(db, owner)
            and not db.execute('SELECT 1 FROM main_work_sources WHERE owner=?', (owner,)).fetchone()
            and not db.execute('SELECT 1 FROM main_conversation_messages WHERE session_id=? AND id<?',
                               (owner, message)).fetchone()):
        match = re.match(r'^(?:请|麻烦)?(?:帮我|替我|给我)((?:整理|准备|写|制作|修改|安排|规划|分析|调查|核对)[^，,。！？：:\n]{1,30})(?:[，,。：:]|$)', text)
    if match or switch:
        title = (match or switch)[1].strip()
        row = db.execute('SELECT number,state FROM main_work_items WHERE owner=? AND title=?', (owner, title)).fetchone()
        if row and (switch or row['state'] not in CLOSED):
            update(db, owner, 'focus', number=row[0])
        elif not row and match and title:
            created = update(db, owner, 'start', title)
            if text.startswith(('独立任务：', '独立任务:')):
                db.execute('INSERT INTO main_work_standalone VALUES (?,?)', (owner, created['number']))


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
        match = re.match(r'已交办后台任务 #(\d+) ', row['receipt'])
        task_id = row['linked'] or (int(match[1]) if match else None)
        if not task_id or not row['request']:
            continue
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
            return
        if db.execute('''SELECT 1 FROM runtime_tasks t JOIN runtime_events e ON e.task_id=t.id
            WHERE t.id=? AND t.status='completed' AND t.session_deleted_at IS NULL AND e.type='artifact_accepted'
            AND json_extract(e.detail,'$.artifact_id')=(SELECT max(id) FROM runtime_artifacts
                WHERE task_id=t.id AND kind='runtime_response')''', (task_id,)).fetchone():
            update(db, owner, 'finish', number=row['number'])


def recall_plan(db, owner, text, *, appended=False, shared=False):
    target = recall_target(text)
    if target is None or not owner:
        return None
    turn = parse_turn(text)
    if turn and turn.action:
        return None
    works = listing(db, owner)
    if shared:
        # 微信只能看到共享会话本身已经讨论过的工作，避免跨接续来源泄露标题。
        visible = {row[0] for row in db.execute("""SELECT DISTINCT w.number FROM main_work_members w
            JOIN main_conversation_messages m ON m.id=w.message JOIN main_work_items i ON i.number=w.number
            WHERE m.session_id=? AND i.owner=? AND i.origin=? AND m.role='user'""", (owner, owner, owner))}
        works = [item for item in works if item['number'] in visible]
    if not works or (works[0]['state'] == '当前' and (not target or len(works) == 1)):
        return None
    exact = [item for item in works if title_key(item['title']) == target]
    partial = [item for item in works if len(target) >= 2 and target in title_key(item['title'])]
    matches = exact or partial
    semantic = not matches and target not in ('', '*')
    if len(matches) == 1 and matches[0]['state'] == '当前':
        return None
    options = matches or works[:8]
    # 确认只适用于原话及当前会话的这一版工作清单。
    revision = db.execute('SELECT count(*) FROM main_conversation_messages WHERE session_id=?', (owner,)).fetchone()[0]
    stamp = sha256(repr((owner, revision - int(appended), text, works)).encode()).hexdigest()
    return {'owner': owner, 'stamp': stamp, 'semantic': semantic,
            'automatic': len(matches) == 1 and bool(exact) and len(target) > 1,
            'works': [{key: row[key] for key in ('number', 'title', 'state')} for row in options]}


def select_recall(db, owner, text, selection):
    plan = recall_plan(db, owner, selection.get('original', text), appended=True)
    if (not plan or plan['stamp'] != selection['stamp']
            or selection['number'] not in {row['number'] for row in plan['works']}):
        raise StateConflict('工作清单或消息已更新，请重新发送这句话。')
    if focus(db, owner) == selection['number']:
        return []
    return [update(db, owner, 'focus', number=selection['number'])]


def batch_plan(db, owner, text):
    from ...domain.work_dialogue import independent_requests
    parts = independent_requests(text)
    if not parts:
        return None
    last = db.execute('SELECT last_message_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
    stamp = sha256(repr(('batch', owner, last, listing(db, owner), text)).encode()).hexdigest()
    works = [{'number': i, 'title': part, 'state': '先做这件，其余记到工作清单'}
             for i, part in enumerate(parts, 1)]
    works.append({'number': len(parts)+1, 'title': '按原话一起处理', 'state': '保留在同一项工作里'})
    return {'batch': True, 'stamp': stamp, 'works': works, 'suggested': None}

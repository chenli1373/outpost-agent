"""本机总会话的工作身份。焦点与历史快照仍按会话管理，不从标题推断同一工作。"""
import json
import re

from ...domain.work_dialogue import names_discussion, numbered_choice, repeated_declaration, selected_title, standing_statements, title_key
from ...domain.work_events import review_observations
from ...domain.preference import one_off_feedback
from ...personalization.privacy import contains_credential
from ...personalization.retirement import RestoreBoundary, SourceFilter
from ..database import StateConflict
from . import work_dreams, work_items


def install(db):
    # origin + number 在显式交接时保持不变；不能把不同来源的旧同号工作合并。
    db.execute('''CREATE TABLE IF NOT EXISTS work_identities (
        id INTEGER PRIMARY KEY AUTOINCREMENT, origin INTEGER NOT NULL, number INTEGER NOT NULL,
        automatic INTEGER NOT NULL CHECK(automatic IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
        UNIQUE(origin,number),
        FOREIGN KEY(origin,number) REFERENCES main_work_items(owner,number) ON DELETE CASCADE)''')
    db.execute('''INSERT INTO work_identities(origin,number,automatic)
        SELECT owner,number,0 FROM main_work_items i WHERE owner=origin AND NOT EXISTS (
            SELECT 1 FROM work_identities k WHERE k.origin=i.owner AND k.number=i.number)''')
    # 只保存两个原文的位置，不再复制对话；移除任一来源即解除关联。
    db.execute('''CREATE TABLE IF NOT EXISTS work_decision_sources (
        decision INTEGER PRIMARY KEY REFERENCES main_work_members(message) ON DELETE CASCADE,
        proposal INTEGER NOT NULL REFERENCES main_work_members(message) ON DELETE CASCADE,
        decision_start INTEGER NOT NULL, decision_length INTEGER NOT NULL,
        option_start INTEGER NOT NULL, option_length INTEGER NOT NULL, CHECK(proposal<decision))''')
    db.execute('CREATE INDEX IF NOT EXISTS work_tasks_by_task ON main_work_tasks(task,receipt)')


def _create(db, owner, title, *, discussion):
    title = ' '.join(title.split())[:64]
    if not title or contains_credential(title):
        title = '未命名工作'
    number = work_items.next_number(db)
    state = '讨论中' if discussion else '进行中'
    db.execute('''INSERT INTO main_work_items SELECT ?,?,?,?,'',coalesce(max(revision),0)+1,?
        FROM main_work_items WHERE owner=?''', (owner, number, title, state, owner, owner))
    db.execute('INSERT INTO work_identities(origin,number,automatic) VALUES (?,?,1)', (owner, number))
    return number


def _by_evidence(db, owner, before, quotes):
    # 只接受同会话中未被更正的唯一原文归属。重复短语、多工作引用不自动合并。
    if not quotes:
        return None
    policy = SourceFilter.load(db)
    found = set()
    for quote in quotes:
        if len(quote.strip()) < 4:
            continue
        rows = db.execute(f'''SELECT i.number,m.id,m.content FROM main_conversation_messages m
            JOIN main_work_members w ON w.message=m.id
            JOIN main_work_items i ON i.owner=m.session_id AND i.number=w.number
            WHERE m.session_id=? AND m.id<? AND m.source IN ('user','reply') AND instr(m.content,?)>0 AND {work_dreams.WORK_EVIDENCE}
            AND i.state IN ('讨论中','进行中','当前') AND NOT EXISTS (
                SELECT 1 FROM main_work_changes c WHERE c.owner=m.session_id AND c.message=m.id)
            ''', (owner, before, quote))
        for row in rows:
            if quote in policy.project(row['id'], row['content']):
                found.add(row['number'])
                if len(found) > 1:
                    return None
    number = next(iter(found), None)
    if number is not None and number in work_items.inactive_context(db, owner).numbers:
        # 引用旧要求并不等于续办。显式关联同一任务时由 bind 优先使用原身份。
        return None
    return number


def _attach(db, owner, number, messages):
    added = db.executemany('INSERT OR IGNORE INTO main_work_members(message,number) VALUES (?,?)',
                           [(message, number) for message in messages]).rowcount
    if added:
        work_dreams.touch(db, owner, number)


def discussion_choice(history, visible, offered):
    """讨论工具已确认这轮是工作讨论。只在已发送且可作为依据的历史内定址。"""
    if len(history) >= 3:
        question, answer, current = history[-3:]
        if (question['source'] == 'user' and answer['source'] == 'reply'
                and question['id'] in visible and answer['id'] in visible):
            pair = numbered_choice(current['content'], visible[answer['id']])
            if pair and (not offered or offered.option in pair[1]):
                return dict(proposal=answer['id'], decision=pair[0], option=pair[1],
                            preceding=(question['id'], visible[question['id']], visible[answer['id']]))
    if not offered or not selected_title(offered.decision, offered.option):
        return None
    sources = [row['id'] for row in history[:-1] if row['source'] == 'reply'
               and offered.option in visible.get(row['id'], '')]
    if len(sources) == 1:
        return dict(proposal=sources[0], **offered.model_dump())


def discussion_start(history, visible):
    if len(history) < 3:
        return None
    question, answer, current = history[-3:]
    if question['source'] != 'user' or answer['source'] != 'reply':
        return None
    prompt, reply = visible.get(question['id']), visible.get(answer['id'])
    if prompt and reply and (topic := repeated_declaration(prompt, reply, current['content'])):
        return dict(title=topic, proposal=answer['id'], preceding=(question['id'], prompt, reply))


def _previous_pair(db, owner, origin, title, choice):
    """首次普通问答到下一轮才明确属于工作时，核对完整原文、主题及相邻关系。"""
    question, prompt, answer = choice['preceding']
    topic = title_key(title)
    if len(topic) < 4 or topic not in title_key(prompt) or contains_credential(prompt) or contains_credential(answer):
        return []
    rows = db.execute("""SELECT m.id,m.source,m.content,
        EXISTS (SELECT 1 FROM main_work_changes WHERE owner=m.session_id AND message=m.id)
        OR EXISTS (SELECT 1 FROM main_work_members WHERE message=m.id)
        OR EXISTS (SELECT 1 FROM main_work_drafts WHERE message=m.id)
        OR EXISTS (SELECT 1 FROM main_work_segments WHERE message=m.id)
        OR EXISTS (SELECT 1 FROM work_dispatch_operations WHERE origin=m.id OR receipt=m.id)
        FROM main_conversation_messages m WHERE m.session_id=? AND m.id>=? AND m.id<?
        ORDER BY m.id LIMIT 3""", (owner, question, origin)).fetchall()
    if list(map(tuple, rows)) != [(question, 'user', prompt, 0), (choice['proposal'], 'reply', answer, 0)]:
        return []
    return [question, choice['proposal']]


def named_discussion(db, owner, origin):
    """当前用户点名且首条用户原文可核实的唯一讨论，不用模型生成的相似标题猜归属。"""
    if not owner or work_dreams.excluded(db, owner) or work_items.focus(db, owner):
        return None
    message = db.execute("""SELECT content FROM main_conversation_messages m WHERE id=? AND session_id=?
        AND source='user' AND role='user' AND NOT EXISTS (
            SELECT 1 FROM main_work_changes WHERE owner=m.session_id AND message=m.id)""", (origin, owner)).fetchone()
    if not message or len(message[0]) > 2000 or contains_credential(message[0]):
        return None
    policy = SourceFilter.load(db)
    query = title_key(policy.project(origin, message[0]))
    if not query or re.search(r'另[一外]|新开|新建|再办|再来一|换个|不要再|不是|无关|同名|比如|假设', query):
        return None
    matches = []
    for row in db.execute("""SELECT i.title,i.number,i.state,k.revision,k.automatic,i.origin
            FROM main_work_items i JOIN work_identities k ON k.origin=i.origin AND k.number=i.number
            WHERE i.owner=?""", (owner,)):
        topic = title_key(row['title'])
        if len(topic) >= 4 and topic in query:
            matches.append((row, topic))
    if len(matches) != 1:
        return None
    row, topic = matches[0]
    if row['state'] != '讨论中' or not row['automatic']:
        return None
    source_owner = row['origin']
    if source_owner != owner:
        linked = db.execute('SELECT origin,through FROM main_work_sources WHERE owner=? AND origin=?',
                            (owner, source_owner)).fetchone()
        if not linked:
            return None
        source_owner = linked['origin']
    if not policy.work_text(db, row['number'], row['title']):
        return None
    source = db.execute("""SELECT m.id,m.content FROM main_work_members w
        JOIN main_conversation_messages m ON m.id=w.message
        WHERE w.number=? AND m.session_id=? AND m.source='user' AND m.id<? ORDER BY m.id LIMIT 1""",
        (row['number'], source_owner, origin)).fetchone()
    if not source or db.execute('''SELECT 1 FROM main_work_changes WHERE owner=? AND message=?
            UNION ALL SELECT 1 FROM main_work_segments WHERE message=?''', (owner, source[0], source[0])).fetchone():
        return None
    if topic in title_key(policy.project(source[0], source[1])):
        return row['number'], row['revision'], source[0], row['title']


def discover_discussion(db, owner, origin):
    """在新总会话中按明确的“继续/恢复 + 主题”发现唯一未派发讨论。

    只返回唯一、未撤销的原工作；不会按相似标题挑选，也不会把普通提及自动变成工作焦点。
    """
    message = db.execute("""SELECT content FROM main_conversation_messages
        WHERE id=? AND session_id=? AND role='user' AND source='user'""", (origin, owner)).fetchone()
    if not message or not re.search(r'继续|接着|恢复|上次', message[0]):
        return None
    query = title_key(message[0])
    policy = SourceFilter.load(db)
    found = []
    for row in db.execute("""SELECT i.owner,i.number,i.title,i.state,i.revision,i.origin,
                                  max(m.id) AS through,min(m.id) AS first
            FROM main_work_items i JOIN main_work_members w ON w.number=i.number
            JOIN main_conversation_messages m ON m.id=w.message AND m.session_id=i.owner
            JOIN main_conversation_sessions s ON s.id=i.owner AND s.archived=0 AND s.work_thread=0
            JOIN work_identities k ON k.origin=i.origin AND k.number=i.number AND k.automatic=1
            WHERE i.owner!=? AND i.state='讨论中' AND i.origin=i.owner
              AND NOT EXISTS (SELECT 1 FROM main_work_changes c WHERE c.owner=i.owner AND c.message=m.id)
            GROUP BY i.owner,i.number""", (owner,)):
        title = policy.project(row['first'], row['title'])
        if title and len(title_key(title)) >= 4 and title_key(title) in query:
            found.append((row, title))
    if len(found) != 1:
        return None
    row, title = found[0]
    if policy.isolated_message(row['first']) or policy.work_text(db, row['number'], title) == '':
        return None
    return dict(row) | {'title': title}


def discussion_candidates(db, owner, origin):
    """为无主题或多主题的“继续”返回少量候选，不预选、不派发任何工作。

    不能只列“讨论中”的自动工作：用户从总会话说“继续”时，可能指向已经派发但仍在进行、暂停或受阻的工作。候选只是消歧材料，直到用户明确选择之前，不建立来源链接、不恢复授权，也不启动 Runtime。
    """
    message = db.execute("SELECT content FROM main_conversation_messages WHERE id=? AND session_id=? AND role='user'",
                         (origin, owner)).fetchone()
    if not message or not re.search(r'继续|接着|恢复|上次', message[0]):
        return []
    policy = SourceFilter.load(db)
    result = []
    for row in db.execute("""SELECT i.owner,i.number,i.title,i.state,i.revision,min(m.id) AS first,max(m.id) AS through
            FROM main_work_items i JOIN main_work_members w ON w.number=i.number
            JOIN main_conversation_messages m ON m.id=w.message AND m.session_id=i.owner
            JOIN main_conversation_sessions s ON s.id=i.owner AND s.archived=0 AND s.work_thread=0
            JOIN work_identities k ON k.origin=i.origin AND k.number=i.number
            WHERE i.owner!=? AND i.state IN ('讨论中','进行中','当前','暂停','受阻','等待中') AND i.origin=i.owner
            GROUP BY i.owner,i.number ORDER BY through DESC LIMIT 12""", (owner,)):
        title = policy.project(row['first'], row['title'])
        if title and not policy.isolated_message(row['first']):
            result.append({'标题': title, '状态': row['state'], '工作编号': row['number'],
                           '来源会话': row['owner'], '最后消息': row['through']})
    return result


def adopt_discussion(db, owner, source):
    """把唯一发现的讨论建立为当前会话的冻结来源链接，不复制其他工作或正文。"""
    if db.execute('SELECT 1 FROM main_work_items WHERE owner=? AND number=?',
                  (owner, source['number'])).fetchone():
        return source['number']
    db.execute('''INSERT INTO main_work_items(owner,number,title,state,note,revision,origin)
                  VALUES (?,?,?,?,?,?,?)''',
               (owner, source['number'], source['title'], '讨论中', '', source['revision'], source['origin']))
    db.execute('INSERT OR REPLACE INTO main_work_sources(owner,origin,through) VALUES (?,?,?)',
               (owner, source['owner'], source['through']))
    return source['number']


def bind(db, owner, origin, reply, title, quotes, *, task=None, batch=False, choice=None, link=None, reference=None, start=None):
    if work_dreams.excluded(db, owner):
        return
    if not db.execute('''SELECT 1 FROM main_conversation_sessions s
        JOIN main_conversation_messages u ON u.session_id=s.id AND u.role='user'
        JOIN main_conversation_messages r ON r.session_id=s.id AND r.role='assistant'
        WHERE s.id=? AND s.work_thread=0 AND s.archived=0 AND u.id=? AND r.id=? AND u.id<r.id
        AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions p WHERE p.session_id=s.id)''',
        (owner, origin, reply)).fetchone():
        return
    if reference and (task is not None or named_discussion(db, owner, origin) != reference):
        raise StateConflict('这项讨论的来源或归属已变化，请重新核对。')
    preceding = _previous_pair(db, owner, origin, title, choice) if choice and 'preceding' in choice else []
    if start and not reference and task is None:
        pair = _previous_pair(db, owner, origin, start['title'], start)
        if pair:
            preceding, title = pair, start['title']
        elif not title:
            return
    if choice:
        choice = {key: value for key, value in choice.items() if key != 'preceding'}
    # 显式焦点已在写消息时绑定；同一回执的重放不增加版本。
    if db.execute('SELECT 1 FROM main_work_members WHERE message=?', (reply,)).fetchone():
        if choice:
            _connect_choice(db, owner, origin, **choice)
        return
    number = reference[0] if reference else None
    if task is not None:
        previous = db.execute('''SELECT w.number FROM main_work_tasks l JOIN main_work_members w ON w.message=l.receipt
            JOIN main_conversation_messages m ON m.id=l.receipt
            JOIN main_work_items i ON i.owner=m.session_id AND i.number=w.number
            WHERE l.task=? AND m.session_id=? ORDER BY l.receipt DESC LIMIT 1''', (task, owner)).fetchone()
        number = previous[0] if previous else None
    if link and not number:
        # 只添加本会话的来源链接，不复制其他会话的讨论、要求、授权或整理策略。
        number = link['number']
        db.execute('''INSERT OR IGNORE INTO main_work_items(owner,number,title,state,note,revision,origin)
            SELECT ?,number,title,'进行中','',0,origin FROM main_work_items WHERE owner=? AND number=?''',
            (owner, link['origin'], number))
    if not preceding:
        number = number or _by_evidence(db, owner, origin, quotes)
    if number is None:
        number = _create(db, owner, title, discussion=task is None)
    else:
        db.execute('''UPDATE work_identities SET revision=revision+1 WHERE number=? AND origin=(
            SELECT origin FROM main_work_items WHERE owner=? AND number=?)''', (number, owner, number))
        db.execute('''UPDATE main_work_items SET revision=(SELECT max(revision)+1 FROM main_work_items WHERE owner=?),
            state=CASE WHEN ? AND state='讨论中' THEN '进行中' ELSE state END WHERE owner=? AND number=?''',
                   (owner, task is not None, owner, number))
    # 复合委托的整段原文不能归入其中一项。分项要求由已核验的 dispatch operation 提供。
    _attach(db, owner, number, [reply] if batch else [*preceding, origin, reply])
    if choice:
        _connect_choice(db, owner, origin, **choice)


def accepted(db, receipt, task):
    row = db.execute('''SELECT r.session_id,o.origin,o.proposal,d.entry,
        EXISTS(SELECT 1 FROM work_dispatch_operations b WHERE b.request_id=o.request_id AND b.position>1) AS batch
        FROM work_dispatch_operations o JOIN conversation_decisions d USING(request_id)
        JOIN main_conversation_messages r ON r.id=o.receipt
        WHERE o.receipt=? AND o.status='accepted' AND d.entry IN ('desktop','cli')''', (receipt,)).fetchone()
    if not row:
        return
    proposal = json.loads(row['proposal'])
    title = proposal.get('title') or proposal.get('display_title') or proposal.get('goal_summary') or ''
    link = None
    if row['entry'] == 'desktop' and proposal.get('action') == 'resume':
        link = local_tasks(db, row['session_id'], task=task).get(task)
    bind(db, row['session_id'], row['origin'], receipt, title, proposal.get('context_quotes', ()),
         task=task, batch=row['batch'], link=link)


def _connect_choice(db, owner, origin, *, proposal, decision, option):
    if contains_credential(option) or not selected_title(decision, option):
        return
    row = db.execute('''SELECT u.content, a.content FROM main_conversation_messages u
        JOIN main_work_members w ON w.message=u.id
        JOIN main_work_members v ON v.number=w.number AND v.message=?
        JOIN main_conversation_messages a ON a.id=v.message AND a.session_id=u.session_id
        WHERE u.id=? AND u.session_id=? AND u.source='user' AND a.source='reply' AND a.id<u.id
        AND NOT EXISTS (SELECT 1 FROM main_work_changes WHERE owner=? AND message IN (u.id,a.id))''',
        (proposal, origin, owner, owner)).fetchone()
    if not row or row[0].count(decision) != 1 or row[1].count(option) != 1:
        return
    # 不允许从否定句中截取肯定的子串。
    start = row[0].index(decision)
    if start and row[0][start - 1] not in '，。；、,; \n':
        return
    db.execute('INSERT OR IGNORE INTO work_decision_sources VALUES (?,?,?,?,?,?)',
               (origin, proposal, start, len(decision), row[1].index(option), len(option)))


def selected_options(records, visible, quotes):
    """只消解本次委托已引用的选择；上下文被裁剪、更正或撤回后不能借此读回。"""
    with records.store.session() as db:
        owner = records._current(db)
        rows = db.execute('''SELECT d.*, m.content AS user_text, a.content AS assistant_text
            FROM work_decision_sources d JOIN main_conversation_messages m ON m.id=d.decision
            JOIN main_conversation_messages a ON a.id=d.proposal AND a.session_id=m.session_id
            WHERE m.session_id=? AND d.decision IN (SELECT value FROM json_each(?))
            AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions WHERE owner=m.session_id)
            AND NOT EXISTS (SELECT 1 FROM main_work_changes WHERE owner=m.session_id
                            AND message IN (d.decision,d.proposal)) ORDER BY d.decision DESC''',
            (owner, json.dumps(list(visible))))
        for row in rows:
            if (visible.get(row['proposal']) != row['assistant_text']
                    or visible.get(row['decision']) != row['user_text']):
                continue
            user = visible[row['decision']]
            start = row['decision_start']
            decision = user[start:start+row['decision_length']]
            if not any(decision in quote and quote in user for quote in quotes):
                continue
            start = row['option_start']
            option = selected_title(decision, visible[row['proposal']][start:start+row['option_length']])
            if option and not any(option in q or q in option for q in quotes):
                return [option]
            break
    return []


# 续办回执不是任务所有权。只保留原会话（包括无跨会话记录的旧库）本身的入口。
# 查询约定 t 是任务，m 是待判断的总会话消息。
OWN_TASK_SQL = """NOT EXISTS (SELECT 1 FROM work_dispatch_sequences seq
    WHERE seq.task=t.id AND seq.owner!=m.session_id)"""


# 跨会话只沿本机派发的首张受理回执定位工作，不能从任务编号或目录反推可见性。
# 历史快照不参与这个查询，撤权、更正、重建范围后不得借旧标题继续定位。
_LOCAL_TASKS = '''SELECT d.task,k.id AS work_id,k.origin,k.number,k.revision AS work_revision,
        nullif(trim(json_extract(o.proposal,'$.display_title')),'') AS display_title
    FROM work_dispatch_sequences d
    JOIN work_dispatch_operations o ON o.receipt=d.first_receipt AND o.origin=d.origin AND o.status='accepted'
    JOIN conversation_decisions c ON c.request_id=o.request_id AND c.entry='desktop'
    JOIN main_work_tasks l ON l.receipt=d.first_receipt AND l.task=d.task
    JOIN main_work_members w ON w.message=l.receipt
    JOIN work_identities k ON k.origin=d.owner AND k.number=w.number AND k.automatic=1
    JOIN main_work_items i ON i.owner=k.origin AND i.number=k.number AND i.state NOT IN ('已取消','搁置')
    JOIN main_conversation_sessions s ON s.id=k.origin AND s.archived=0 AND s.work_thread=0
    JOIN runtime_tasks t ON t.id=d.task AND t.mode='interactive' AND t.session_deleted_at IS NULL AND NOT t.session_archived
    JOIN runtime_permissions g ON g.task_id=t.id AND (g.state='declared' OR
        (g.state='authorized' AND julianday(g.expires_at)>julianday('now')))
    WHERE NOT EXISTS (SELECT 1 FROM proactive_chat_sessions p WHERE p.session_id=s.id)
      AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions e WHERE e.owner=s.id)
      AND NOT EXISTS (SELECT 1 FROM main_work_changes x WHERE x.owner=s.id AND x.message IN (o.origin,o.receipt))
      AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=d.task AND e.type='material_scope_reset')'''


def local_tasks(db, owner, *, task=None):
    """实时的本机 Main 索引。仅用于候选与版本核对，不生成工具权限。"""
    if not db.execute('''SELECT 1 FROM main_conversation_sessions s WHERE s.id=? AND s.work_thread=0
        AND s.archived=0 AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions p WHERE p.session_id=s.id)
        AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions e WHERE e.owner=s.id)''', (owner,)).fetchone():
        return {}
    rows = db.execute(_LOCAL_TASKS + " AND i.state!='已完成'" + (' AND d.task=?' if task is not None else ''),
                      (task,) if task is not None else ())
    isolated = set(RestoreBoundary.load(db).works)
    return {row['task']: dict(row) for row in rows if row['number'] not in isolated}


def bind_review(origin, db, owner, reply):
    """只关联明确点名的原文评价；既不是验收，也不恢复或续办工作。"""
    row = db.execute("""SELECT content FROM main_conversation_messages m
        WHERE m.id=? AND m.session_id=? AND m.source='user' AND m.role='user' AND m.id<?
        AND NOT EXISTS (SELECT 1 FROM main_work_changes WHERE owner=? AND message=m.id)
        AND NOT EXISTS (SELECT 1 FROM main_work_members WHERE message=m.id)""",
        (origin, owner, reply, owner)).fetchone()
    if not row or len(row[0]) > 1000 or not any(review_observations(row[0])):
        return
    text = row[0]
    if (work_items.focus(db, owner) or one_off_feedback(text) or contains_credential(text)
            or re.search(r'不是|不要|无关|同名|比如|假设|[?？]', text)):
        return
    policy = SourceFilter.load(db)
    if policy.project(origin, text) != text:
        return
    query = title_key(text)
    matches = [item for item in db.execute('SELECT number,title FROM main_work_items WHERE owner=?', (owner,))
               if len(topic := title_key(item['title'])) >= 4 and topic in query]
    if len(matches) != 1:
        return
    number, title = matches[0]
    if policy.work_text(db, number, title) != title:
        return
    # 只收独立评价，不把同一条消息中别的话题并入工作材料。
    sentences = (part.strip() for part in re.split(r'[。；;！!\n]', text))
    if any(part and title_key(title) not in title_key(part) and not any(review_observations(part))
           for part in sentences):
        return
    tasks = db.execute(_LOCAL_TASKS + """ AND k.origin=? AND k.number=? AND t.status='completed'
        AND EXISTS (SELECT 1 FROM work_notice_state n JOIN runtime_artifacts a ON a.id=n.artifact
            WHERE n.task=t.id AND n.receipt=d.first_receipt AND n.message<? AND a.task_id=t.id
            AND a.kind='runtime_response' AND a.status IN ('ready','accepted')) LIMIT 2""",
        (owner, number, origin)).fetchall()
    if len(tasks) == 1:
        _attach(db, owner, number, [origin])


def linked_receipts(db, owner, task):
    """卡片只向实际参与该任务的本地总会话展示同一工作内的有效要求。"""
    link = local_tasks(db, owner, task=task).get(task)
    if not link:
        return []
    rows = db.execute('''SELECT m.session_id, l.receipt FROM main_work_tasks l
        JOIN main_conversation_messages m ON m.id=l.receipt
        JOIN main_conversation_sessions s ON s.id=m.session_id AND s.work_thread=0 AND s.archived=0
        JOIN work_dispatch_operations o ON o.receipt=m.id AND o.status='accepted'
        JOIN main_conversation_messages u ON u.id=o.origin AND u.session_id=m.session_id AND u.role='user'
        JOIN conversation_decisions c ON c.request_id=o.request_id AND c.entry='desktop'
        JOIN main_work_members w ON w.message=l.receipt AND w.number=?
        JOIN main_work_items i ON i.owner=s.id AND i.number=w.number AND i.origin=?
        WHERE l.task=? AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions e WHERE e.owner=s.id)
          AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions p WHERE p.session_id=s.id)
          AND NOT EXISTS (SELECT 1 FROM main_work_changes x WHERE x.owner=s.id AND x.message IN (o.origin,o.receipt))''',
        (link['number'], link['origin'], task)).fetchall()
    return [row['receipt'] for row in rows] if any(row['session_id'] == owner for row in rows) else []


def standing_context(db, owner, origin, query):
    """交付结束不等于项目约束结束。只回查本会话明确点名的原始讨论，不引入旧委托和成果。"""
    if not query or work_items.focus(db, owner) or work_dreams.excluded(db, owner):
        return []
    candidates = db.execute("""SELECT i.number,i.title,m.id,m.content FROM main_work_items i
        JOIN work_identities k ON k.origin=i.owner AND k.number=i.number AND k.automatic=1
        JOIN main_work_members w ON w.number=i.number
        JOIN main_conversation_messages m ON m.session_id=i.owner AND m.id=w.message
        WHERE i.owner=? AND i.origin=i.owner AND i.state='进行中' AND m.id<? AND m.source='user'
          AND m.role='user' AND NOT EXISTS (SELECT 1 FROM main_work_changes c WHERE c.owner=i.owner AND c.message=m.id)
          AND NOT EXISTS (SELECT 1 FROM work_dispatch_operations o WHERE o.origin=m.id)
          AND NOT EXISTS (SELECT 1 FROM main_work_segments s WHERE s.message=m.id)
        ORDER BY m.id DESC""", (owner, origin))
    matches = {}
    policy = SourceFilter.load(db)
    for row in candidates:
        content = policy.project(row['id'], row['content'])
        if (not contains_credential(row['content']) and names_discussion(query, row['title'], content)
                and (parts := list(standing_statements(content)))):
            matches.setdefault(row['number'], []).append((row['id'], parts))
    if len(matches) != 1:
        return []
    number, entries = next(iter(matches.items()))
    tasks = work_items.execution_states(db, owner).get(number, {})
    if not tasks or work_items.execution_state(tasks) != '已完成':
        return []
    task = max(tasks)
    if not linked_receipts(db, owner, task):
        return []
    items = [dict(kind='项目持续要求', id=message, task=task, text=part)
             for message, parts in reversed(entries) for part in parts]
    return items if len(items) <= 8 and sum(len(item['text']) for item in items) <= 1600 else []


def requirement_context(db, owner, task):
    """已参与者点名原任务时，按执行版本补齐跨会话原文，不引用模型摘要或工具输出。"""
    receipts = linked_receipts(db, owner, task)
    if not receipts:
        return None
    rows = db.execute('''WITH versions AS (
        SELECT json_extract(detail,'$.input_id') AS input_id,
               json_extract(detail,'$.task_revision') AS revision
        FROM runtime_events WHERE task_id=? AND type='user_message')
        SELECT o.receipt, o.proposal, u.id origin, u.content, u.session_id,
               coalesce(v.revision,q.task_revision) AS revision,
               CASE WHEN q.status='queued' THEN '已排队'
                    WHEN EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='input_superseded'
                        AND json_extract(e.detail,'$.input_id')=v.input_id) THEN '已被替代'
                    WHEN EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='task_revision_applied'
                        AND json_extract(e.detail,'$.input_id')=v.input_id) THEN '已采用' ELSE '已接收' END AS state
        FROM main_work_tasks l JOIN runtime_tasks t ON t.id=l.task
        JOIN work_dispatch_operations o ON o.receipt=l.receipt
        JOIN main_conversation_messages u ON u.id=o.origin AND u.role='user'
        LEFT JOIN work_receipt_queue r ON r.receipt=l.receipt
        LEFT JOIN runtime_input_queue q ON q.id=r.queue_id AND q.task_id=l.task AND q.source='local'
        LEFT JOIN versions v ON v.input_id=coalesce(l.input_id,q.runtime_message_id)
        WHERE l.task=? AND l.receipt IN (SELECT value FROM json_each(?))
          AND (v.revision IS NOT NULL OR q.status='queued')
        ORDER BY revision DESC LIMIT 5''', (task, task, json.dumps(receipts))).fetchall()
    if not any(row['session_id'] != owner for row in rows):
        return None
    changes = []
    remaining = 3600
    policy = SourceFilter.load(db)
    for row in rows:
        proposal = json.loads(row['proposal'])
        parts = [proposal[key] for key in ('shared_prefix', 'fragment', 'shared_suffix') if proposal.get(key)]
        if not parts or any(part not in row['content'] for part in parts):
            break
        text = policy.project(row['origin'], '\n'.join(parts))
        if not text.strip():
            break
        remaining -= len(text.encode())
        if remaining < 0 or contains_credential(text):
            break
        changes.append({'回执': row['receipt'], '要求版本': row['revision'], '接收状态': row['state'], '原文': text})
    if changes:
        return {'任务': task, '要求变更': changes[::-1], '早期要求已省略': changes[-1]['要求版本'] != 1}

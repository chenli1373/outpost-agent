"""总会话工作记录。只保存原文引用，跨会话范围冻结在交接时的最后一条消息。"""

from datetime import datetime, timedelta
from hashlib import sha256
from heapq import nlargest
from itertools import chain
import json
from pathlib import Path
import re

from ...domain.conversation_quality import anchors, distinct_history, excerpt, pressure, recent_start, topic_terms
from ...domain.preference import limits_previous_feedback, one_off_feedback
from ...domain.work_summary import WorkSummary, compact_facts
from ...domain.work_events import events_from_statement, repeated_methods, review_observations
from ...personalization.privacy import ensure_memory_safe
from ...personalization.retirement import SourceFilter
from ..database import StateConflict
from . import work_dreams, work_identity, work_items, work_outputs


SCHEMA = work_outputs.SCHEMA + '''
CREATE TABLE IF NOT EXISTS main_work_sources (
    owner INTEGER REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
    origin INTEGER REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
    through INTEGER NOT NULL, PRIMARY KEY(owner,origin)
);
CREATE TABLE IF NOT EXISTS main_work_index (
    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS main_question_answers (
    answer INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    question INTEGER NOT NULL REFERENCES main_conversation_messages(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS main_work_changes (
    owner INTEGER REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
    message INTEGER REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
    replacement TEXT NOT NULL, changed_at TEXT, PRIMARY KEY(owner,message)
);
'''


def classify(role, text):
    if role != 'user':
        return '助手回复'
    if re.search('改为|改成|说错|更正|撤销|取消|作废|纠正|不再|换成|之前的不用', text):
        return '用户变更'
    if re.search('下一步|接下来|待办|尚未|还没|完成了|已完成|进度|目标', text):
        return '目标与进度'
    if re.search('确认|确定|决定|就用|就按|采用|选定|按这个|同意', text):
        return '用户选择'
    if re.search('必须|只允许|限制|不能|禁止|不要|暂缓|先不|优先|要求|不超过|预算|保留|默认', text):
        return '用户要求'
    return '用户原话'


def rebuild_index_page(db, after, *, limit=128):
    """只核对原消息的类别，不生成工作、授权、选择或模型回执。会话内更正在读取时覆盖。"""
    policy = SourceFilter.load(db)
    rows = db.execute(f"""SELECT m.id,m.role,m.content,i.kind,
        s.work_thread=0 AND p.session_id IS NULL AND x.owner IS NULL
        AND ((m.role='user' AND m.source='user') OR
             (m.role='assistant' AND m.source IN ('reply','work_receipt')
              AND {work_dreams.WORK_EVIDENCE})) AS eligible
        FROM main_conversation_messages m LEFT JOIN main_conversation_sessions s ON s.id=m.session_id
        LEFT JOIN proactive_chat_sessions p ON p.session_id=s.id
        LEFT JOIN main_learning_exclusions x ON x.owner=s.id
        LEFT JOIN main_work_index i ON i.message=m.id
        WHERE m.id>? ORDER BY m.id LIMIT ?""", (after, limit))
    changed, obsolete = [], []
    count = 0
    for count, row in enumerate(rows, 1):
        after = row['id']
        text = policy.project(after, row['content']) if row['eligible'] else ''
        if text.strip():
            kind = classify(row['role'], text)
            if kind != row['kind']:
                changed.append((after, kind))
        elif row['kind'] is not None:
            obsolete.append((after,))
    db.executemany('DELETE FROM main_work_index WHERE message=?', obsolete)
    db.executemany('''INSERT INTO main_work_index(message,kind) VALUES (?,?)
        ON CONFLICT(message) DO UPDATE SET kind=excluded.kind''', changed)
    return after if count == limit else None


def _terms(text):
    return set(re.findall(r'(?=([\u4e00-\u9fff]{2}))', text)) | set(re.findall('[a-z0-9_]{2,}', text.lower()))


def _task_info(db, message, text):
    link = db.execute('SELECT task FROM main_work_tasks WHERE receipt=?', (message,)).fetchone()
    number = link[0] if link else work_outputs.task_number(text)
    if not number or not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
        return text
    task = db.execute('SELECT status FROM runtime_tasks WHERE id=? AND session_deleted_at IS NULL', (number,)).fetchone()
    if not task:
        return f'任务 #{number} 已不可用'
    names = []
    for row in db.execute("""SELECT type,detail FROM runtime_events WHERE task_id=?
            AND type IN ('project_artifact_archived','user_message') ORDER BY id DESC LIMIT 12""", (number,)):
        detail = json.loads(row['detail'])
        if row['type'] == 'user_message':
            names.extend('材料 ' + Path(path).name for path in detail.get('inbox_paths', []))
        elif not Path(detail['path']).name.startswith('runtime-'):
            names.append('产物 ' + Path(detail['path']).name)
    return ' · '.join([f'任务 #{number}', task['status'], *list(dict.fromkeys(names))[:6]])


class WorkContext:
    @staticmethod
    def _current(db):
        return db.execute('SELECT session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]

    @staticmethod
    def _entries(db, owner, *, before=None, after=0, query='', exact=None, search=False, item_number=None, summary=None, recall=False, focused=False, inactive=None):
        if not owner:
            return []
        if item_number is None and not exact and not search:
            item_number = work_items.focus(db, owner)
        rows = db.execute(f'''WITH scope(origin,through) AS (
              SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
            SELECT m.id,m.session_id,m.role,m.source,substr(m.content,coalesce(seg.start,0)+1) AS content,i.kind,c.replacement,q.question,w.number
            FROM scope JOIN main_conversation_messages m ON m.session_id=scope.origin AND m.id<=scope.through
            LEFT JOIN main_work_segments seg ON seg.message=m.id
            LEFT JOIN main_work_members w ON w.message=m.id
            LEFT JOIN main_work_items wi ON wi.owner=m.session_id AND wi.number=w.number
            LEFT JOIN work_identities k ON k.origin=wi.origin AND k.number=w.number
            LEFT JOIN main_work_index i ON i.message=m.id
            LEFT JOIN main_question_answers q ON q.answer=m.id
            LEFT JOIN main_work_changes c ON c.owner=? AND c.message=m.id
            WHERE (? IS NULL OR coalesce(w.number,0)=? OR (?=0 AND k.automatic=1)) AND (? IS NULL OR m.id=?) AND m.id<? AND (m.id>? OR m.source='work_receipt')
              AND {work_dreams.WORK_EVIDENCE} AND m.source NOT IN ('proactive','work_notice') AND (c.replacement IS NULL OR c.replacement!='')
            ORDER BY m.id''', (owner, owner, owner, item_number, item_number, item_number, exact, exact, before or 2**63-1, after))
        items = []
        questions = {}
        terms = _terms(query[:200])
        keywords = anchors(query) if not search and not exact else ()
        policy = SourceFilter.load(db)
        for row in rows:
            if inactive and (row['number'] in inactive.numbers or row['id'] in inactive.messages):
                continue
            text = policy.project(row['id'], row['replacement'] or row['content'])
            if not text.strip():
                continue
            original = text
            text, relevance = excerpt(text, keywords)
            if recall and (not relevance or row['source'] == 'work_receipt'):
                continue
            if summary is not None and (row['role'] == 'user' or row['replacement']):
                summary.add(row['id'], original)
            cached = row['kind'] if original == row['content'] else None
            kind = '用户更正' if row['replacement'] else cached or classify(row['role'], original)
            if row['question'] and not row['replacement']:
                questions[row['id']] = row['question']
                kind = '用户回答'
            if row['role'] == 'user' and not row['replacement'] and re.match(r'^我选第[1-8]项(?:，补充要求：|$)', text):
                kind = '用户选择'
            if row['source'] == 'work_receipt' and not row['replacement']:
                kind = '任务状态'
            if search and query.lower() not in text.lower():
                continue
            if kind == '助手回复' and not exact and text.strip('。！! .') in ('好', '好的', '收到', '明白', '可以'):
                continue
            score = len(terms & _terms(text[:1500])) if terms else 0
            score += 80 * relevance
            if query and (position := text.lower().find(query.lower())) >= 0:
                score += 100
                if position >= 260 and len(text) > 480:
                    text = '…' + text[position-80:position+380] + '…'
            if not exact and not relevance and len(text) > 480:
                text = text[:260] + ' … ' + text[-200:]
            items.append((score, {'id': row['id'], 'session': row['session_id'], 'kind': kind, 'text': text}))
        if exact:
            return [item for _, item in items]
        # 固定保留开场目标、变更、回执和最近的讨论。其余位置按问题检索原话。
        selected = {}
        def take(pairs):
            for _, item in pairs:
                selected[item['id']] = item
        if recall:
            return [item for _, item in sorted(items, key=lambda entry: (entry[0], entry[1]['id']))[-3:]]
        if focused:
            # 长会话的主题查询只返回与当前主题有证据关联的原话；不能把最近
            # 的审批、其他任务状态和无关计划按固定类别一并带入模型。
            focus = topic_terms(query)
            # 长的连续主题词优先；例如“小水獭”命中时不因“小水壶”等
            # 二字片段把其他任务的正文带入。只有没有可靠长词命中时才退回二字词。
            long_focus = {term for term in focus if len(term) >= 3}
            long_ranked = []
            short_ranked = []
            for _, item in items:
                terms = topic_terms(item['text'][:1500])
                long_match = len(long_focus & terms)
                short_match = len(focus & terms)
                if long_match:
                    long_ranked.append((long_match, item['id'], item))
                elif short_match:
                    short_ranked.append((short_match, item['id'], item))
            ranked = long_ranked or short_ranked
            ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
            return [item for _, _, item in sorted(ranked[:8], key=lambda entry: entry[1])]
        take(items[:1])
        take(items[-5:])
        for kind in ('用户变更', '用户更正', '用户选择', '用户回答', '用户要求', '目标与进度', '任务状态'):
            matches = [entry for entry in items if entry[1]['kind'] == kind]
            take(matches[-3:])
        take(sorted((entry for entry in items if entry[0]), key=lambda entry: entry[0])[-4:])
        # 简短确认必须连同所确认的上一条建议一起提供。
        for previous, current in zip(items, items[1:]):
            if (current[1]['id'] in selected and current[1]['kind'] in ('用户选择', '用户回答')
                    and questions.get(current[1]['id'], previous[1]['id']) == previous[1]['id']
                    and current[1]['session'] == previous[1]['session'] and previous[1]['kind'] == '助手回复'):
                take([previous])
        result = [item for _, item in items[-20:]] if search else [selected[key] for key in sorted(selected)]
        for item in result:
            if item['kind'] == '任务状态':
                item['text'] = _task_info(db, item['id'], item['text'])
        return result

    def _references(self, db, owner, current):
        if not current:
            return []
        refs = db.execute("""SELECT message FROM main_work_refs WHERE owner=? AND number=?
            ORDER BY message LIMIT 4""", (owner, current))
        return [dict(item, kind='用户指定参考资料', text=item['text'][:480])
                for ref in refs for item in self._entries(db, owner, exact=ref[0])]

    def adjacent_discussion(self, history, *, db=None, owner=None):
        if db is None:
            with self.store.session() as connection:
                return self.adjacent_discussion(history, db=connection, owner=self._current(connection))
        # 保留紧邻的普通讨论，支持“按刚才的说法修改 #...”而不带入其他任务回执。
        recent = history[-1:]
        if (len(history) >= 3 and history[-3]['role'] == 'user' and history[-2]['source'] == 'reply'
                and not any(re.search(r'[#＃][0-9]', r['content']) for r in history[-3:-1])
                and not db.execute('''SELECT 1 FROM work_dispatch_operations WHERE receipt=?
                    UNION ALL SELECT 1 FROM main_work_changes WHERE owner=? AND message IN (?,?)''',
                    (history[-2]['id'], owner, history[-2]['id'], history[-3]['id'])).fetchone()):
            recent = history[-3:]
        return recent

    def numbered_work_context(self, history, *, session_id=None, shared=None):
        """按当前消息的显式引用检索。只决定提供哪些资料，不判断请求的动作。"""
        if not history or history[-1]['role'] != 'user':
            return None
        query = history[-1]['content']
        numbers = set()
        for match in re.finditer(r'[#＃]([1-9][0-9]{0,17})(?![0-9])', query):
            if not query[:match.start()].rstrip().endswith(('计划','回执','消息','版本','材料','产物','文件','审批')):
                numbers.add(int(match[1]))
        if not numbers:
            return None
        if shared is not None:
            numbers.intersection_update(shared)
        with self.store.session() as db:
            owner = session_id or self._current(db)
            rows = db.execute("""SELECT l.task,max(m.id) AS receipt FROM main_work_tasks l
                JOIN main_conversation_messages m ON m.id=l.receipt
                LEFT JOIN main_work_changes c ON c.owner=m.session_id AND c.message=m.id
                WHERE m.session_id=? AND m.id<? AND c.message IS NULL
                AND l.task IN (SELECT value FROM json_each(?)) GROUP BY l.task ORDER BY l.task LIMIT 32""",
                (owner, history[-1]['id'], json.dumps(sorted(numbers)))).fetchall()
            policy = SourceFilter.load(db)
            rows = [row for row in rows if not policy.isolated_message(row['receipt'])]
            if not rows and not re.search(r'(?<!定时)任务\s*[#＃][1-9]', query):
                return None
            # 不展开历史结果、路径、任务名称或其他批次；实时详情由 manage_work 复核。
            refs = [{'id':row['receipt'], 'kind':'任务引用', 'text':f"任务 #{row['task']}"} for row in rows]
            if shared is None and len(numbers) == 1 and rows and db.execute("""
                    SELECT 1 FROM runtime_tasks t WHERE t.id=? AND t.status='blocked'
                      AND t.session_deleted_at IS NULL AND t.session_archived=0
                      AND (SELECT reason FROM runtime_attempts WHERE task_id=t.id ORDER BY number DESC LIMIT 1)
                           IN ('user_input_required','question_deferred')""", (rows[0]['task'],)).fetchone():
                # 回答缺项时由原 Worker 保留问题和约束，不重新执行上一条的重建要求。
                refs[0]['kind'] = '等待用户补充的任务引用'
                return history[-1:], refs
            # 只有本机单项续办可用的交付线索。混合产物、未完成或缺记录时不猜测。
            if shared is None and len(numbers) == 1 and rows and db.execute("""
                    SELECT 1 FROM runtime_tasks t WHERE t.id=? AND t.status='completed'
                      AND t.session_deleted_at IS NULL AND t.session_archived=0
                      AND EXISTS (SELECT 1 FROM runtime_artifacts a WHERE a.task_id=t.id
                          AND a.kind='runtime_response' AND a.session_id=(SELECT id FROM runtime_sessions
                              WHERE task_id=t.id AND role='executor' ORDER BY attempt DESC,id DESC LIMIT 1))
                      AND NOT EXISTS (SELECT 1 FROM runtime_artifacts a WHERE a.task_id=t.id
                          AND a.kind!='runtime_response')""", (rows[0]['task'],)).fetchone():
                refs[0]['text'] += '（历史产物仅有聊天回复，未登记文件）'
            recent = self.adjacent_discussion(history, db=db, owner=owner)
            # 本机紧邻的同任务修改可以作为重新选材的原文。不能把整批、旧 Worker 或助手产物带回来。
            if (shared is None and len(numbers) == 1 and rows and len(history) >= 3
                    and history[-2]['source'] == 'work_receipt' and history[-2]['id'] == rows[0]['receipt']
                    and history[-3]['source'] == 'user'
                    and len(history[-3]['content']) <= 4096):
                previous = history[-3]
                if db.execute("""SELECT 1 FROM work_dispatch_operations o
                        JOIN main_work_tasks l ON l.receipt=o.receipt
                        JOIN runtime_tasks t ON t.id=l.task
                        JOIN runtime_messages m ON m.id=l.input_id
                        JOIN main_conversation_messages u ON u.id=o.origin
                        WHERE o.receipt=? AND o.origin=? AND o.status='accepted' AND u.session_id=?
                        AND t.session_deleted_at IS NULL AND t.session_archived=0
                        AND u.content=? AND coalesce(m.input_text,m.content)=u.content AND m.role='user'
                        AND m.session_id=(SELECT id FROM runtime_sessions WHERE task_id=l.task AND role='executor'
                            ORDER BY attempt DESC,id DESC LIMIT 1)
                        AND NOT EXISTS (SELECT 1 FROM main_work_changes WHERE owner=u.session_id AND message=u.id)
                        AND NOT EXISTS (SELECT 1 FROM work_dispatch_operations WHERE origin=o.origin AND receipt<>o.receipt)""",
                        (rows[0]['receipt'], previous['id'], owner, previous['content'])).fetchone():
                    recent = [previous, history[-1]]
            return recent, refs

    def conversation_context(self, history, *, identity=None, byte_limit=24000, hints=None):
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._current(db)
            changes = dict(db.execute('SELECT message,replacement FROM main_work_changes WHERE owner=?', (owner,)))
            current = work_items.focus(db, owner)
            reference = None
            dispatch = (hints or {}).get('dispatch') or {}
            if (not current and dispatch.get('origin') == history[-1]['id'] and hints.get('channel') in ('desktop', 'cli')
                    and not hints.get('named_work') and history[-1]['source'] == 'user'):
                reference = work_identity.named_discussion(db, owner, history[-1]['id'])
                if not reference and (discovered := work_identity.discover_discussion(db, owner, history[-1]['id'])):
                    current = work_identity.adopt_discussion(db, owner, discovered)
                    reference = (current, discovered['revision'], discovered['first'], discovered['title'])
                elif not reference:
                    candidates = work_identity.discussion_candidates(db, owner, history[-1]['id'])
                    if re.search(r'继续|接着|恢复|上次', history[-1]['content']):
                        # 空结果也要显式记录“已核查但没有可恢复项”。否则模型只看到
                        # 普通工作概览，可能把旧工作误当成用户当前要继续的目标。
                        hints['discussion_candidates'] = candidates
                if reference:
                    hints['discussion_ref'] = reference
                    current = reference[0]
            inactive = work_items.InactiveContext() if current else work_items.inactive_context(
                db, owner, named_task=(hints or {}).get('named_work'))
            # 自动关联只提供接续索引，不等于用户手动切换焦点。保留正常对话的连续性。
            members = dict(db.execute('''SELECT w.message,w.number FROM main_work_members w
                JOIN main_conversation_messages m ON m.id=w.message
                LEFT JOIN main_work_items wi ON wi.owner=m.session_id AND wi.number=w.number
                LEFT JOIN work_identities k ON k.origin=wi.origin AND k.number=w.number
                WHERE w.message BETWEEN ? AND ? AND (?!=0 OR coalesce(k.automatic,0)=0
                    OR w.number IN (SELECT value FROM json_each(?)))''',
                (history[0]['id'], history[-1]['id'], current, json.dumps(sorted(inactive.numbers)))))
            segments = dict(db.execute('SELECT message,start FROM main_work_segments WHERE message BETWEEN ? AND ?',
                                       (history[0]['id'], history[-1]['id'])))
            history = [dict(row, content=row['content'][segments[row['id']]:]) if row['id'] in segments else row
                       for row in history]
            recent = [row if row['id'] not in changes else dict(row, content=changes[row['id']], role='user', source='user')
                      for row in history if (members.get(row['id'], 0) == current or reference and row['id'] == history[-1]['id'])
                      and row['id'] not in inactive.messages
                      and changes.get(row['id'], True)]
            policy = SourceFilter.load(db)
            history = policy.history(history)
            recent = policy.history(recent)
            if not history:
                return [], []
            if recent:
                if hints is not None and pressure(recent, lambda text: classify('user', text) == '用户变更', byte_limit):
                    hints['long_work'] = (owner, current)
                recent = recent[recent_start(recent, byte_limit):]
                history = recent
            snapshot = None
            if current and db.execute('SELECT 1 FROM main_dream_policy WHERE owner=? AND identity=?',
                                      (owner, identity)).fetchone():
                snapshot = work_dreams.latest(db, owner, current)
            through = snapshot['through'] if snapshot else 0
            if snapshot:
                recent = [row for row in recent if row['id'] > through or row['source'] == 'work_receipt'
                          or row in recent[-3:]]
            summary = WorkSummary(retain_all=bool(reference), topic=reference[3] if reference else '') if current or len(history) >= 16 else None
            focused = bool((hints or {}).get('dispatch', {}).get('focused_topic'))
            earlier = self._entries(db, owner, before=history[0]['id'], after=through,
                                    query=history[-1]['content'], summary=summary, focused=focused, inactive=inactive, item_number=current)
            if snapshot:
                # 空闲摘要没有保留全部细节，明确的编号或短语按原工作范围回查。
                if anchors(history[-1]['content']):
                    visible = {row['id'] for row in recent + earlier}
                    matches = self._entries(db, owner, before=through + 1, query=history[-1]['content'], recall=True, item_number=current)
                    earlier.extend(item for item in matches if item['id'] not in visible)
                # 跨批次的简短选择可能指向上一批末尾的方案，整理失败时同样需要这段原话。
                if through < history[0]['id']:
                    boundary = self._entries(db, owner, exact=through)
                    if boundary and boundary[0]['kind'] == '助手回复':
                        earlier.insert(0, dict(boundary[0], text=boundary[0]['text'][:2000]))
                selected = compact_facts(snapshot['facts'], history[-1]['content'])
                earlier.append({'历史工作摘要': selected, '截至消息': through})
            # 短对话已完整提供。交接或长对话时，再补充筛选之前提取的重要约束和进度。
            if summary and (earlier or len(recent) > 16):
                for row in recent[:-1]:
                    if row['role'] == 'user' and row['id'] > through:
                        summary.add(row['id'], row['content'])
                if facts := summary.rows(include_revoked=True):
                    if reference:
                        facts = compact_facts(facts, history[-1]['content'])
                    earlier.append({'当前工作摘要': facts})
            for row in recent:
                if row['source'] == 'work_receipt' and row['id'] not in changes:
                    row['content'] = _task_info(db, row['id'], row['content'])
            if not focused and not reference:
                earlier.extend(self._references(db, owner, current))
                overview = work_items.listing(db, owner, limit=8, explicit_only=True)
                overview = [dict(item, title=title, note=policy.work_text(db, item['number'], item['note']))
                            for item in overview if (title := policy.work_text(db, item['number'], item['title']))]
                if overview:
                    earlier.append({'未完成工作': overview, '当前事项编号': current or None})
                if hints is not None and 'discussion_candidates' in hints:
                    earlier.append({'可继续的讨论候选': hints['discussion_candidates']})
            return distinct_history(recent, earlier)

    def _summary(self, db, owner, number):
        snapshot = work_dreams.latest(db, owner, number)
        summary = WorkSummary()
        through = snapshot['through'] if snapshot else 0
        entries = self._entries(db, owner, item_number=number, after=through, summary=summary)
        if not snapshot:
            return {'summary': summary.rows()}
        delta = summary.rows() or [{'section': '新增原话', 'id': row['id'], 'text': row['text']}
                                   for row in entries if row['kind'].startswith('用户')][-3:]
        return {'snapshot': snapshot, 'summary': snapshot['facts'] + delta}

    def work_results(self):
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._current(db)
            return {'tasks': work_outputs.outputs(db, owner), 'drafts': work_outputs.drafts(db, owner),
                    'scope': [owner, work_items.focus(db, owner)]}

    def record_draft_path(self, message, path):
        with self.store.session() as db:
            db.execute('INSERT INTO main_saved_drafts VALUES (?,?)', (message, str(path)))

    def work_draft(self, message):
        with self.store.session() as db:
            db.execute('BEGIN')
            for item in work_outputs.drafts(db, self._current(db), message=message):
                if item['id'] == message:
                    return item
            raise StateConflict('这份稿子已经移除或不在当前工作里。请重新选择。')

    def work_outputs(self):
        with self.store.session() as db:
            db.execute('BEGIN')
            return work_outputs.outputs(db, self._current(db))

    @staticmethod
    def _event_sources(db, owner, number, *, numbers=None):
        rows = db.execute("""WITH scope(origin,through) AS (
            SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
            SELECT coalesce(w.number,0) AS work,m.id,m.session_id,m.created_at,c.replacement,c.changed_at,
                   substr(m.content,coalesce(seg.start,0)+1) AS content
            FROM scope JOIN main_conversation_messages m ON m.session_id=origin AND m.id<=through
            LEFT JOIN main_work_members w ON w.message=m.id
            LEFT JOIN main_work_segments seg ON seg.message=m.id
            LEFT JOIN main_work_changes c ON c.owner=? AND c.message=m.id
            WHERE m.role='user' AND m.source='user' AND coalesce(w.number,0) IN (SELECT value FROM json_each(?))
            AND (c.replacement IS NULL OR c.replacement!='') ORDER BY m.id""",
            (owner, owner, owner, json.dumps([number] if numbers is None else numbers)))
        policy = SourceFilter.load(db)
        for row in rows:
            text = policy.project(row['id'], row['replacement'] or row['content'])
            if not text.strip():
                continue
            try:
                ensure_memory_safe('work_event', text)
            except StateConflict:
                continue
            yield row, text

    def work_patterns(self):
        return self.work_pattern_report()['items']

    def work_pattern_report(self, *, inbox=None):
        """只在当前会话可见、与当前工作同项目的已验收事项中核对原话。"""
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._current(db)
            receipts = []
            report = self.patterns_for(db, owner, work_items.focus(db, owner), receipts=receipts)
            if inbox is not None and report['items']:
                from ...rsi.versions import version_state
                project = report['project']
                rows = db.execute("""SELECT id,key,status FROM memories WHERE scope=?
                    AND key GLOB 'work_method_*' ORDER BY id DESC""", (f'{inbox}:project:{project}',)).fetchall()
                usage = work_outputs.preference_usage(db, receipts, inbox, project) if rows else {}
                for group in report['items']:
                    for row in rows:
                        if self.method_reviewed([row['key']], project, group):
                            group['preference'] = {'id': row['id'], 'status': row['status']}
                            if row['status'] == 'confirmed' and row['id'] in usage:
                                group['preference']['latest'] = usage[row['id']]
                            break
                    if number := self.suggested_skill(db, project, group):
                        group['suggestion'] = {'id': number, 'state': version_state(db, number)['state']}
            return report

    @staticmethod
    def patterns_for(db, owner, focus, *, receipts=None):
        if work_dreams.excluded(db, owner):
            return {'items': [], 'reason': 'private'}
        if not focus:
            return {'items': [], 'reason': 'no_work'}
        if not list(work_outputs.acceptance_events(db, owner, focus)):
            return {'items': [], 'reason': 'unaccepted'}
        # 包括未验收的关联任务，不能把混合项目的反馈归入某一个项目。
        items = db.execute("""WITH scope(origin,through) AS (
            SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM main_work_sources WHERE owner=?)
            SELECT i.number, min(p.directory) AS directory FROM scope s
            JOIN main_conversation_messages m ON m.session_id=s.origin AND m.id<=s.through
            JOIN main_work_members w ON w.message=m.id
            JOIN main_work_items i ON i.number=w.number AND i.owner=?
            LEFT JOIN main_work_tasks link ON link.receipt=m.id
            LEFT JOIN runtime_tasks t ON t.id=link.task AND t.session_deleted_at IS NULL
            LEFT JOIN runtime_project_sessions p ON p.task_id=t.id
            WHERE m.source='work_receipt' AND i.state!='已取消'
            GROUP BY i.number,i.revision HAVING count(*)=count(p.directory) AND count(DISTINCT p.directory)=1
            ORDER BY i.revision DESC""", (owner, owner, owner))
        projects = {row['number']: row['directory'] for row in items}
        if focus not in projects:
            return {'items': [], 'reason': 'project'}
        numbers = [n for n, directory in projects.items() if directory == projects[focus]]
        receipts = work_outputs.latest_acceptances(db, owner, numbers, history=receipts)
        by_work = {}
        for row, text in WorkContext._event_sources(db, owner, None, numbers=list(receipts)):
            number = row['work']
            if one_off_feedback(text):
                entries = by_work.get(number)
                if entries and limits_previous_feedback(text):
                    previous = db.execute("""SELECT id FROM main_conversation_messages WHERE session_id=? AND id<?
                        AND role='user' AND source='user' ORDER BY id DESC LIMIT 1""", (row['session_id'],row['id'])).fetchone()
                    while previous and entries and entries[-1][1]['message'] == previous['id']:
                        entries.pop()
                continue
            receipt = receipts[number]
            for observation in review_observations(text):
                source = dict(work=number, task=receipt['task'], message=row['id'], artifact=receipt['artifact'])
                by_work.setdefault(number, []).append((observation, source))
        observations = (item for number in numbers for item in by_work.get(number, ()))
        groups = repeated_methods(observations)
        project = sha256(projects[focus].encode()).hexdigest()
        for group in groups:
            group['revision'] = WorkContext.method_revision(owner, project, group)
        return {'items': groups, 'project': project}

    @staticmethod
    def method_sources(group):
        # Keep the first two independent approvals stable when more praise arrives.
        anchors = {}
        for source in sorted(group['support'], key=lambda item: item['message']):
            anchors.setdefault(source['task'], source)
            if len(anchors) == 2:
                break
        exceptions = sorted(group['exceptions'], key=lambda item: item['message'])
        return list(anchors.values()), exceptions

    @staticmethod
    def method_revision(owner, project, group):
        anchors, exceptions = WorkContext.method_sources(group)
        evidence = json.dumps([owner, project, group['method'], anchors, exceptions], sort_keys=True)
        return sha256(evidence.encode()).hexdigest()

    @staticmethod
    def suggested_skill(db, project, group):
        # 只比较已在当前会话重新核实的证据，交接不改变同一组来源的身份。
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='skill_practice_receipts'").fetchone():
            return None
        evidence = WorkContext.method_revision(0, project, group)
        row = db.execute('SELECT candidate FROM skill_practice_receipts WHERE evidence=?', (evidence,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def method_reviewed(keys, project, group):
        # Compare inherited evidence using the original session id. A new review
        # still has to present the current session's revision before it can save.
        for key in keys:
            if not key.startswith('work_method_'):
                continue
            parts = key.split('_')
            if len(parts) != 5 or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 19:
                continue
            if parts[4] == WorkContext.method_revision(int(parts[2]), project, group):
                return True
        return False

    def work_events(self, *, decisions_only=False, review=False):
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._current(db)
            number = work_items.focus(db, owner)
            def candidates():
                for row, text in self._event_sources(db, owner, number):
                    stamp = row['changed_at'] if row['replacement'] else row['created_at']
                    events = events_from_statement(text, stamp)
                    if review:
                        events = chain(events, review_observations(text))
                    for event in events:
                        if decisions_only and event['kind'] not in ('用户决定', '用户变更'):
                            continue
                        yield dict(event, message=row['id'], session=row['session_id'], original_at=row['created_at'],
                                   recorded_at=stamp, corrected=bool(row['replacement']))
                if not decisions_only and not review:
                    yield from work_outputs.output_events(db, owner, number)
                    yield from work_outputs.acceptance_events(db, owner, number)

            def order(pair):
                index, event = pair
                stamp = event['recorded_at'] or event['original_at']
                return datetime.fromisoformat(stamp).timestamp(), index

            if review:
                # 独立保留验收依据，避免被后续对话挤出时间线。
                receipts = list(work_outputs.acceptance_events(db, owner, number))[:5]
                if not receipts:
                    return {'work': number, 'items': []}
                groups = {}
                for pair in enumerate(candidates()):
                    group = groups.setdefault(pair[1]['kind'], [])
                    group.append(pair)
                    group[:] = nlargest(3, group, key=order)
                notes = nlargest(15, chain.from_iterable(groups.values()), key=order)
                return {'work': number, 'items': receipts + [event for _, event in notes]}
            recent = nlargest(20, enumerate(candidates()), key=order)
            return {'work': number, 'items': [event for _, event in reversed(recent)]}

    def work_options(self, query=''):
        stamp = ''
        if query.startswith(('昨天', '前天', '今天')):
            stamp = (self.clock().date() - timedelta(days={'昨天': 1, '前天': 2, '今天': 0}[query[:2]])).isoformat()
            query = query[2:].removeprefix('的')
        with self.store.session() as db:
            db.execute('BEGIN')
            current = self._current(db)
            policy = SourceFilter.load(db)
            # 游标仍指向实际最后一条消息，不能用匹配到的旧消息代替接续水位。
            sessions = db.execute("""SELECT s.id,max(m.id) AS last,max(m.created_at) AS updated_at
                FROM main_conversation_sessions s JOIN main_conversation_messages m ON m.session_id=s.id
                WHERE s.archived=0 AND s.work_thread=0 AND s.id NOT IN (SELECT session_id FROM proactive_chat_sessions)
                GROUP BY s.id ORDER BY last DESC""")
            options = []
            for session in sessions:
                rows = db.execute(f"""SELECT m.id,m.role,m.created_at,coalesce(c.replacement,m.content) AS text
                    FROM main_conversation_messages m LEFT JOIN main_work_changes c
                    ON c.owner=m.session_id AND c.message=m.id
                    WHERE m.session_id=? AND m.source IN ('user','reply','work_receipt')
                    AND {work_dreams.WORK_EVIDENCE} ORDER BY m.id""",
                    (session['id'],))
                title = None
                found = False
                for row in rows:
                    text = policy.project(row['id'], row['text'])
                    if not text.strip():
                        continue
                    if title is None and row['role'] == 'user':
                        title = text[:72]
                    if row['created_at'].startswith(stamp) and query.lower() in text.lower():
                        found = True
                    if title and found:
                        break
                if found:
                    options.append(dict(session, title=title))
            active = next((item for item in options if item['id'] == current), None)
            return {'current': active, 'others': [item for item in options if item != active]}

    def work_action(self, action, *, source=None, last=None, number=None, text='', message_id=None, next_topic=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            owner = self._current(db)
            if message_id is not None:
                latest = db.execute('SELECT max(id) FROM main_conversation_messages WHERE session_id=?', (owner,)).fetchone()[0]
                if latest != message_id:
                    raise StateConflict('会话已变化，请重新核对操作。')
            if next_topic and action not in ('hold', 'wait', 'review', 'finish', 'cancel_item'):
                raise StateConflict('请先明确当前话题的处理方式。')
            work_items.archive_accepted(db, source if action == 'continue' else owner)
            if action in ('reference', 'unreference'):
                current = work_items.focus(db, owner)
                if not current or not number or not self._entries(db, owner, exact=number):
                    raise StateConflict('先选择当前工作，再指定要引用的工作记录编号。')
                if action == 'reference':
                    existing = {row[0] for row in db.execute(
                        'SELECT message FROM main_work_refs WHERE owner=? AND number=?', (owner, current))}
                    if number not in existing and len(existing) >= 4:
                        raise StateConflict('每项工作最多引用四条资料。可先说“取消引用记录 编号”，已引用 ' +
                                            '、'.join(map(str, sorted(existing))))
                    db.execute('INSERT OR IGNORE INTO main_work_refs VALUES (?,?,?)', (owner, current, number))
                else:
                    db.execute('DELETE FROM main_work_refs WHERE owner=? AND number=? AND message=?', (owner, current, number))
                return {'session': owner}
            if action == 'summary':
                current = work_items.focus(db, owner)
                if not current:
                    return {'works': [], 'summary': []}
                return {'works': work_items.listing(db, owner, limit=1), **self._summary(db, owner, current)}
            if action in work_items.ACTIONS:
                if action in ('overview', 'archives'):
                    return {'works': work_items.listing(db, owner, archived=action == 'archives')}
                owner = self._active_session(db)
                item = work_items.update(db, owner, action, text, number)
                result = {'works': [item]}
                if next_topic:
                    target = work_items._resolve(db, owner, next_topic, exact=True)
                    if target and target['number'] == item['number']:
                        raise StateConflict('不能同时结束并切回同一话题。')
                    result['works'].append(work_items.update(db, owner, 'focus', number=target['number']) if target
                                           else work_items.update(db, owner, 'start', next_topic))
                if action == 'inspect_item':
                    result.update(self._summary(db, owner, item['number']))
                    result['items'] = self._entries(db, owner, item_number=item['number'])
                return result
            if action == 'continue':
                self.require_main_session(source, db=db)
                row = db.execute('SELECT max(id) FROM main_conversation_messages WHERE session_id=?', (source,)).fetchone()
                if not last or row[0] != last:
                    raise StateConflict('原会话已更新，请重新选择。')
                owner = db.execute('''INSERT INTO main_conversation_sessions(model_selection)
                    SELECT model_selection FROM main_conversation_sessions WHERE id=? RETURNING id''', (source,)).fetchone()[0]
                work_items.freeze(db, source, owner)
                db.execute('INSERT INTO main_work_standalone SELECT ?,number FROM main_work_standalone WHERE owner=?',
                           (owner, source))
                db.execute('INSERT INTO main_work_refs SELECT ?,number,message FROM main_work_refs WHERE owner=?',
                           (owner, source))
                db.execute('INSERT INTO main_work_sources SELECT ?,origin,through FROM main_work_sources WHERE owner=?',
                           (owner, source))
                db.execute('INSERT INTO main_work_sources VALUES (?,?,?)', (owner, source, last))
                db.execute('INSERT INTO main_work_changes(owner,message,replacement,changed_at) SELECT ?,message,replacement,changed_at FROM main_work_changes WHERE owner=?',
                           (owner, source))
                work_dreams.inherit(db, owner, source)
                db.execute('UPDATE proactive_chat_state SET session_id=?,activity_revision=activity_revision+1 WHERE id=1', (owner,))
            if action in ('correct', 'remove', 'original'):
                if not number or not self._entries(db, owner, exact=number):
                    raise StateConflict('找不到这条工作记录，请先说“查看交接记录”。')
                if action == 'original':
                    row = db.execute('SELECT content FROM main_conversation_messages WHERE id=?', (number,)).fetchone()
                    return {'original': row[0]}
                if action == 'correct' and not text.strip():
                    raise StateConflict('请写明更正后的内容。')
                db.execute('INSERT OR REPLACE INTO main_work_changes(owner,message,replacement,changed_at) VALUES (?,?,?,?)',
                           (owner, number, text.strip() if action == 'correct' else '', self.clock().isoformat()))
                member = db.execute('SELECT number FROM main_work_members WHERE message=?', (number,)).fetchone()
                if member and db.execute('SELECT 1 FROM main_work_items WHERE owner=? AND number=?', (owner, member[0])).fetchone():
                    work_dreams.touch(db, owner, member[0], invalidate=True)
            if action == 'clear':
                db.execute('''DELETE FROM main_work_refs WHERE owner=? AND message IN
                    (SELECT id FROM main_conversation_messages WHERE session_id!=?)''', (owner, owner))
                db.execute('DELETE FROM main_work_items WHERE owner=? AND origin!=?', (owner, owner))
                db.execute('''DELETE FROM main_work_changes WHERE owner=? AND message IN
                    (SELECT id FROM main_conversation_messages WHERE session_id!=?)''', (owner, owner))
                db.execute('DELETE FROM main_work_sources WHERE owner=?', (owner,))
            current = work_items.focus(db, owner)
            details = self._summary(db, owner, current) if action in ('continue', 'export') and current else {'summary': []}
            items = self._entries(db, owner, query=text, search=bool(text and action == 'show'))
            if action == 'export' or action == 'show' and not text:
                items.extend(self._references(db, owner, work_items.focus(db, owner)))
            return {'session': owner, 'works': work_items.listing(db, owner, limit=8), 'items': items,
                    **details}

"""总会话工作记录。只保存原文引用，跨会话范围冻结在交接时的最后一条消息。"""

from datetime import timedelta
import json
from pathlib import Path
import re

from ..database import StateConflict


SCHEMA = '''
CREATE TABLE IF NOT EXISTS daily_work_sources (
    owner INTEGER REFERENCES daily_chat_sessions(id) ON DELETE CASCADE,
    origin INTEGER REFERENCES daily_chat_sessions(id) ON DELETE CASCADE,
    through INTEGER NOT NULL, PRIMARY KEY(owner,origin)
);
CREATE TABLE IF NOT EXISTS daily_work_index (
    message INTEGER PRIMARY KEY REFERENCES daily_chat_messages(id) ON DELETE CASCADE,
    kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_work_changes (
    owner INTEGER REFERENCES daily_chat_sessions(id) ON DELETE CASCADE,
    message INTEGER REFERENCES daily_chat_messages(id) ON DELETE CASCADE,
    replacement TEXT NOT NULL, PRIMARY KEY(owner,message)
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


def _terms(text):
    return set(re.findall(r'(?=([\u4e00-\u9fff]{2}))', text)) | set(re.findall('[a-z0-9_]{2,}', text.lower()))


def _task_info(db, text):
    match = re.match(r'已交办后台任务 #(\d+) ', text)
    if not match or not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
        return text
    number = int(match[1])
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
    def _entries(db, owner, *, before=None, query='', exact=None, search=False):
        if not owner:
            return []
        rows = db.execute('''WITH scope(origin,through) AS (
              SELECT ?,9223372036854775807 UNION ALL SELECT origin,through FROM daily_work_sources WHERE owner=?)
            SELECT m.id,m.session_id,m.role,m.source,m.content,i.kind,c.replacement
            FROM scope JOIN daily_chat_messages m ON m.session_id=origin AND m.id<=through
            LEFT JOIN daily_work_index i ON i.message=m.id
            LEFT JOIN daily_work_changes c ON c.owner=? AND c.message=m.id
            WHERE m.id<? AND m.source NOT IN ('work_route','proactive') AND (c.replacement IS NULL OR c.replacement!='')
            ORDER BY m.id''', (owner, owner, owner, before or 2**63-1))
        items = []
        terms = _terms(query[:200])
        for row in rows:
            if exact and row['id'] != exact:
                continue
            text = row['replacement'] or row['content']
            kind = '用户更正' if row['replacement'] else row['kind'] or classify(row['role'], text)
            if row['source'] == 'work_receipt' and not row['replacement']:
                kind = '任务状态'
            if search and query.lower() not in text.lower():
                continue
            if kind == '助手回复' and not exact and text.strip('。！! .') in ('好', '好的', '收到', '明白', '可以'):
                continue
            score = len(terms & _terms(text[:1500])) if terms else 0
            if query and (position := text.lower().find(query.lower())) >= 0:
                score += 100
                if position >= 260 and len(text) > 480:
                    text = '…' + text[position-80:position+380] + '…'
            if not exact and len(text) > 480:
                text = text[:260] + ' … ' + text[-200:]
            items.append((score, {'id': row['id'], 'session': row['session_id'], 'kind': kind, 'text': text}))
        if exact:
            return [item for _, item in items]
        # 固定保留开场目标、变更、回执和最近的讨论。其余位置按问题检索原话。
        selected = {}
        def take(pairs):
            for _, item in pairs:
                selected[item['id']] = item
        take(items[:1])
        take(items[-5:])
        for kind in ('用户变更', '用户更正', '用户选择', '用户要求', '目标与进度', '任务状态'):
            matches = [entry for entry in items if entry[1]['kind'] == kind]
            take(matches[-3:])
        take(sorted((entry for entry in items if entry[0]), key=lambda entry: entry[0])[-4:])
        # 简短确认必须连同所确认的上一条建议一起提供。
        for previous, current in zip(items, items[1:]):
            if (current[1]['id'] in selected and current[1]['kind'] == '用户选择'
                    and current[1]['session'] == previous[1]['session'] and previous[1]['kind'] == '助手回复'):
                take([previous])
        result = [item for _, item in items[-20:]] if search else [selected[key] for key in sorted(selected)]
        for item in result:
            if item['kind'] == '任务状态':
                item['text'] = _task_info(db, item['text'])
        return result

    def conversation_context(self, history):
        with self.store.session() as db:
            owner = self._current(db)
            # 对长对话保留最近完整轮次，更早部分按原文引用和相关性筛选。
            if len(history) == 64 or sum(len(row['content']) for row in history) > 24000:
                history = history[-16:]
            changes = dict(db.execute('SELECT message,replacement FROM daily_work_changes WHERE owner=?', (owner,)))
            recent = [row if row['id'] not in changes else dict(row, content=changes[row['id']], role='user', source='user')
                      for row in history if changes.get(row['id'], True)]
            earlier = self._entries(db, owner, before=history[0]['id'], query=history[-1]['content'])
            for row in recent:
                if row['source'] == 'work_receipt' and row['id'] not in changes:
                    row['content'] = _task_info(db, row['content'])
            return recent, earlier

    def work_options(self, query=''):
        stamp = ''
        if query.startswith(('昨天', '前天', '今天')):
            stamp = (self.clock().date() - timedelta(days={'昨天': 1, '前天': 2, '今天': 0}[query[:2]])).isoformat()
            query = query[2:].removeprefix('的')
        with self.store.session() as db:
            current = self._current(db)
            options = [dict(row) for row in db.execute('''SELECT s.id,max(m.id) AS last,
                max(m.created_at) AS updated_at,(SELECT substr(content,1,72) FROM daily_chat_messages
                WHERE session_id=s.id AND role='user' ORDER BY id LIMIT 1) AS title
                FROM daily_chat_sessions s JOIN daily_chat_messages m ON m.session_id=s.id
                WHERE s.archived=0 AND s.id IS NOT (SELECT proactive_session_id FROM proactive_chat_state WHERE id=1)
                GROUP BY s.id HAVING max(m.created_at LIKE ? AND instr(lower(m.content),lower(?))>0)
                ORDER BY last DESC''', (stamp + '%', query))]
            active = next((item for item in options if item['id'] == current), None)
            return {'current': active, 'others': [item for item in options if item != active]}

    def work_action(self, action, *, source=None, last=None, number=None, text=''):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            owner = self._current(db)
            if action == 'continue':
                self.require_daily_session(source, db=db)
                row = db.execute('SELECT max(id) FROM daily_chat_messages WHERE session_id=?', (source,)).fetchone()
                if not last or row[0] != last:
                    raise StateConflict('原会话已更新，请重新选择。')
                owner = db.execute('''INSERT INTO daily_chat_sessions(model_selection)
                    SELECT model_selection FROM daily_chat_sessions WHERE id=? RETURNING id''', (source,)).fetchone()[0]
                db.execute('INSERT INTO daily_work_sources SELECT ?,origin,through FROM daily_work_sources WHERE owner=?',
                           (owner, source))
                db.execute('INSERT INTO daily_work_sources VALUES (?,?,?)', (owner, source, last))
                db.execute('INSERT INTO daily_work_changes SELECT ?,message,replacement FROM daily_work_changes WHERE owner=?',
                           (owner, source))
                db.execute('UPDATE proactive_chat_state SET session_id=?,activity_revision=activity_revision+1 WHERE id=1', (owner,))
            if action in ('correct', 'remove', 'original'):
                if not number or not self._entries(db, owner, exact=number):
                    raise StateConflict('找不到这条工作记录，请先说“查看交接记录”。')
                if action == 'original':
                    row = db.execute('SELECT content FROM daily_chat_messages WHERE id=?', (number,)).fetchone()
                    return {'original': row[0]}
                if action == 'correct' and not text.strip():
                    raise StateConflict('请写明更正后的内容。')
                db.execute('INSERT OR REPLACE INTO daily_work_changes VALUES (?,?,?)',
                           (owner, number, text.strip() if action == 'correct' else ''))
            if action == 'clear':
                db.execute('''DELETE FROM daily_work_changes WHERE owner=? AND message IN
                    (SELECT id FROM daily_chat_messages WHERE session_id!=?)''', (owner, owner))
                db.execute('DELETE FROM daily_work_sources WHERE owner=?', (owner,))
            return {'session': owner, 'items': self._entries(db, owner, query=text, search=bool(text and action == 'show'))}

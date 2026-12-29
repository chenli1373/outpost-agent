"""对模型和派生记录屏蔽已撤销的个人事实；保留原始对话用于用户回查。"""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import re
from unicodedata import normalize

from ..domain.preference import EXPLICIT_MEMORY, chat_preference, practice_key
from ..persistence.database import StateConflict


# 与工作摘录一样按原话边界匹配。不通过词项、模糊子串或单独的“值”删除其他要求。
_BOUNDARY = re.compile(r'(?<=[。！？，；,;\n\r])')


def fact_signature(text):
    value = normalize('NFKC', text.strip().rstrip('。！!，；').strip())
    pair = chat_preference(value) or practice_key(value)
    return sha256(json.dumps(pair, ensure_ascii=False).encode()).hexdigest()


def retire(db, number):
    """调用者持有写事务。事实失效与旧来源水位必须一起提交。"""
    row = db.execute("""SELECT value FROM memories WHERE id=? AND scope='global'
        AND kind IN ('user','preference','feedback') AND status IN ('confirmed','disabled')""", (number,)).fetchone()
    if not row:
        return
    through = None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='proactive_chat_state'").fetchone():
        through = db.execute('SELECT last_message_id FROM proactive_chat_state WHERE id=1').fetchone()
    ticket = db.execute('SELECT coalesce(max(id),0) FROM tickets').fetchone()[0]
    if db.execute('''INSERT INTO memory_source_exclusions(memory_id,signature,through,ticket_through)
                     VALUES (?,?,?,?) ON CONFLICT(memory_id) DO UPDATE SET
                     through=max(through,excluded.through),ticket_through=max(ticket_through,excluded.ticket_through)
                     WHERE through<excluded.through OR ticket_through<excluded.ticket_through''',
                  (number, fact_signature(row[0]), through[0] if through else 0, ticket)).rowcount:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('chat_source_epoch',hex(randomblob(16)))")
        # 主动聊天交接始终从原会话和当前排除范围重建，不能继续保留旧摘要副本。
        if through:
            db.execute("UPDATE proactive_chat_sessions SET handoff_summary='' WHERE handoff_summary!=''")


@dataclass(frozen=True)
class RestoreBoundary:
    """恢复时保留人工查阅，不把未核实的既有记录当成新依据。只记编号，不保留正文。"""
    messages: int = 0
    tickets: int = 0
    memories: int = 0
    sessions: tuple[tuple[int, int], ...] = ()
    works: tuple[int, ...] = ()

    @classmethod
    def load(cls, db):
        row = db.execute("SELECT value FROM settings WHERE key='memory_restore_boundary'").fetchone()
        if not row:
            return cls()
        try:
            data = json.loads(row[0])
            if isinstance(data, dict) and set(data) == set(cls.__annotations__):
                value = cls(**(data | {'sessions': tuple(map(tuple, data['sessions'])), 'works': tuple(data['works'])}))
                numbers = [value.messages, value.tickets, value.memories, *value.works]
                for session, through in value.sessions:
                    numbers.extend((session, through))
                if all(type(n) is int and 0 <= n < 2**63 for n in numbers):
                    return value
        except (TypeError, ValueError):
            pass
        raise StateConflict('无法核对恢复前的记忆范围。')

    def save(self, db):
        db.execute("INSERT OR REPLACE INTO settings VALUES ('memory_restore_boundary',?)",
                   (json.dumps(asdict(self)),))

    def hidden_messages(self, db):
        return frozenset(row[0] for owner, through in self.sessions for row in db.execute(
            'SELECT id FROM main_conversation_messages WHERE session_id=? AND id<=?', (owner, through)))


def require_fresh_ticket(db, scope, text, ticket, *, memory_id=None):
    boundary = RestoreBoundary.load(db)
    if (ticket and ticket <= boundary.tickets) or (memory_id and memory_id <= boundary.memories):
        raise StateConflict('恢复前的记忆来源尚未核实。')
    if scope == 'global' and ticket and db.execute("""SELECT 1 FROM memory_source_exclusions
            WHERE signature=? AND ticket_through>=? LIMIT 1""", (fact_signature(text), ticket)).fetchone():
        raise StateConflict('这条建议的原始依据已失效，不能重新使用。')


def revision(db):
    return tuple(map(tuple, db.execute("""SELECT key,value FROM settings
        WHERE key IN ('chat_source_epoch','chat_grant_revision') ORDER BY key""")))


@dataclass(frozen=True)
class SourceFilter:
    limits: dict[str, int]
    through: int
    isolated: int = 0
    hidden: frozenset = frozenset()
    works: frozenset = frozenset()

    @classmethod
    def load(cls, db):
        boundary = RestoreBoundary.load(db)
        limits = {}
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='memory_source_exclusions'").fetchone():
            limits = dict(db.execute('SELECT signature,max(through) FROM memory_source_exclusions GROUP BY signature'))
        return cls(limits, max(limits.values(), default=0), boundary.messages,
                   boundary.hidden_messages(db), frozenset(boundary.works))

    def work_text(self, db, work, text):
        if work in self.works:
            return ''
        if not self.limits:
            return text
        first = db.execute('SELECT min(message) FROM main_work_members WHERE number=?', (work,)).fetchone()[0]
        return self.project(first or 0, text)

    def isolated_message(self, number):
        return number in self.hidden or number <= self.isolated and self.isolated > 0

    def _retired(self, number, text):
        # 保持既有指纹格式，只在核对旧原文时剥离明确的保存请求前缀和分隔符。
        if self.limits.get(fact_signature(text), -1) >= number:
            return True
        raw = text.strip().rstrip('。！!，；,;').strip()
        if match := EXPLICIT_MEMORY.fullmatch(raw):
            raw = match[1]
        return raw != text.strip().rstrip('。！!，；').strip() and self.limits.get(fact_signature(raw), -1) >= number

    def project(self, number, text):
        if self.isolated_message(number):
            return ''
        if not text or number > self.through or not self.limits:
            return text
        if self._retired(number, text):
            return ''
        parts = _BOUNDARY.split(text)
        if len(parts) == 1:
            return text
        return ''.join(part for part in parts if not part.strip() or not self._retired(number, part))

    def history(self, rows):
        if not self.limits and not self.isolated and not self.hidden:
            return rows
        return [dict(row, content=text) for row in rows
                if (text := self.project(row['id'], row['content']))
                or (not row['content'] and not self.isolated_message(row['id']))]

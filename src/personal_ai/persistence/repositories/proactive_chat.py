"""主会话、主动生成额度及可恢复触发状态。"""

from contextlib import nullcontext
from datetime import datetime, timedelta
import json
import random
import re
import time
from datetime import time as clock_time

from ...config import settings

from ...domain.questions import model_question
from ..database import StateConflict
from .. import chat_schema
from . import work_dreams, work_items, work_outputs
from ...domain.work_versions import draft_request
from .work_context import SCHEMA, WorkContext, classify


class StaleQuestion(StateConflict):
    def __init__(self):
        super().__init__('原问题已过期或会话已变化。请查看最新消息，直接说出你的要求。')


class ProactiveChatRecords(WorkContext):
    def __init__(self, store, *, clock=None, interval=None):
        self.store = store
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._legacy_interval = interval is not None
        self.interval = interval or random.uniform
        self.defaults = settings()
        self._last_tick = None
        with store.session() as db:
            upgrade = chat_schema.begin_upgrade(db, work_items.SCHEMA + SCHEMA + work_dreams.SCHEMA + '''
                CREATE TABLE IF NOT EXISTS proactive_chat_state (
                    id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL DEFAULT 0,
                    paused INTEGER NOT NULL DEFAULT 0, last_user_at TEXT, next_due_at TEXT,
                    last_generated_at TEXT, daily_date TEXT, generated_count INTEGER NOT NULL DEFAULT 0,
                    sent_count INTEGER NOT NULL DEFAULT 0, unanswered_count INTEGER NOT NULL DEFAULT 0,
                    task_id INTEGER, generation_status TEXT NOT NULL DEFAULT 'idle', updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS main_conversation_messages (
                    id INTEGER PRIMARY KEY, role TEXT NOT NULL, source TEXT NOT NULL,
                    content TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS main_conversation_memory_recall (
                    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                    available INTEGER NOT NULL, selected INTEGER NOT NULL,
                    memory_ids TEXT NOT NULL, estimated_tokens INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS main_conversation_generations (
                    id INTEGER PRIMARY KEY, source TEXT NOT NULL, status TEXT NOT NULL,
                    activity_at TEXT, started_at TEXT NOT NULL, message_id INTEGER,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS main_conversation_tool_events (
                    id INTEGER PRIMARY KEY, generation_id INTEGER NOT NULL REFERENCES main_conversation_generations(id) ON DELETE CASCADE,
                    tool TEXT NOT NULL, phase TEXT NOT NULL, status TEXT, detail TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS main_conversation_tool_events_generation
                    ON main_conversation_tool_events(generation_id,id);
                CREATE TABLE IF NOT EXISTS main_conversation_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    archived INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS main_conversation_web_reads (
                    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                    generation INTEGER NOT NULL, created_at TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS main_conversation_handoff_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_session_id INTEGER NOT NULL REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
                    target_task_id INTEGER,
                    handoff_type TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    confirmed_requirements TEXT NOT NULL DEFAULT '[]',
                    open_questions TEXT NOT NULL DEFAULT '[]',
                    context_refs TEXT NOT NULL DEFAULT '[]',
                    excluded_content TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            ''')
            if 'diagnostics' not in {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_memory_recall)')}:
                db.execute('ALTER TABLE main_conversation_memory_recall ADD COLUMN diagnostics TEXT')
            if 'changed_at' not in {row['name'] for row in db.execute('PRAGMA table_info(main_work_changes)')}:
                db.execute('ALTER TABLE main_work_changes ADD COLUMN changed_at TEXT')
            if 'model_selection' not in {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_sessions)')}:
                db.execute('ALTER TABLE main_conversation_sessions ADD COLUMN model_selection TEXT')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(proactive_chat_state)')}
            for name, definition in {'min_hours': 'REAL NOT NULL DEFAULT 2',
                                     'max_hours': 'REAL NOT NULL DEFAULT 4',
                                     'daily_limit': 'INTEGER NOT NULL DEFAULT 3',
                                     'awake_start': "TEXT NOT NULL DEFAULT '08:00'",
                                     'awake_end': "TEXT NOT NULL DEFAULT '22:00'",
                                     'sleep_limit': 'INTEGER NOT NULL DEFAULT 0',
                                     'min_idle_minutes': 'INTEGER NOT NULL DEFAULT 45',
                                     'jitter_minutes': 'INTEGER NOT NULL DEFAULT 30',
                                     'max_unanswered': 'INTEGER NOT NULL DEFAULT 2',
                                     'sleep_sent_count': 'INTEGER NOT NULL DEFAULT 0',
                                     'pause_reason': "TEXT NOT NULL DEFAULT 'none'",
                                     'proactive_session_id': 'INTEGER', 'proactive_read_through': 'INTEGER NOT NULL DEFAULT 0',
                                     'activity_at': 'TEXT', 'activity_revision': 'INTEGER NOT NULL DEFAULT 0',
                                     'hidden_through_message_id': 'INTEGER NOT NULL DEFAULT 0'}.items():
                if name not in columns:
                    db.execute(f'ALTER TABLE proactive_chat_state ADD COLUMN {name} {definition}')
            generation_columns = {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_generations)')}
            if 'activity_revision' not in generation_columns:
                db.execute('ALTER TABLE main_conversation_generations ADD COLUMN activity_revision INTEGER NOT NULL DEFAULT 0')
            if not db.execute('SELECT 1 FROM proactive_chat_state WHERE id=1').fetchone():
                db.execute('''INSERT INTO proactive_chat_state(
                    id,updated_at,daily_limit,awake_start,awake_end,sleep_limit,
                    min_idle_minutes,jitter_minutes,max_unanswered)
                    VALUES (1,?,?,?,?,?,?,?,?)''',
                    (self.clock().isoformat(), self.defaults.proactive_chat_daily_limit,
                     self.defaults.proactive_chat_awake_start, self.defaults.proactive_chat_awake_end,
                     self.defaults.proactive_chat_sleep_limit, self.defaults.proactive_chat_min_idle_minutes,
                     self.defaults.proactive_chat_jitter_minutes, self.defaults.proactive_chat_max_unanswered))
            if 'session_id' not in columns:
                db.execute('ALTER TABLE proactive_chat_state ADD COLUMN session_id INTEGER')
                db.execute('ALTER TABLE proactive_chat_state ADD COLUMN last_message_id INTEGER NOT NULL DEFAULT 0')
                db.execute('ALTER TABLE main_conversation_messages ADD COLUMN session_id INTEGER REFERENCES main_conversation_sessions(id)')
                db.execute('UPDATE proactive_chat_state SET last_message_id=(SELECT coalesce(max(id),0) FROM main_conversation_messages)')
                if db.execute('''SELECT 1 FROM main_conversation_messages WHERE id>(
                    SELECT hidden_through_message_id FROM proactive_chat_state WHERE id=1) LIMIT 1''').fetchone():
                    session_id = self._active_session(db)
                    db.execute('''UPDATE main_conversation_messages SET session_id=? WHERE id>(
                        SELECT hidden_through_message_id FROM proactive_chat_state WHERE id=1)''', (session_id,))
            # 只在升级时划定历史边界，避免以后新增的偏好让无关旧对话突然不可用。
            if not db.execute("SELECT 1 FROM settings WHERE key='legacy_recall_through'").fetchone():
                through = 0
                if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone()
                        and db.execute("SELECT 1 FROM memories WHERE scope IN ('global','channel:wechat') LIMIT 1").fetchone()):
                    through = db.execute('SELECT last_message_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
                db.execute("INSERT INTO settings VALUES ('legacy_recall_through',?)", (str(through),))
            if 'image_count' not in {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_messages)')}:
                db.execute('ALTER TABLE main_conversation_messages ADD COLUMN image_count INTEGER NOT NULL DEFAULT 0')
            db.execute('CREATE INDEX IF NOT EXISTS main_conversation_message_session ON main_conversation_messages(session_id,id)')
            db.execute('CREATE INDEX IF NOT EXISTS main_conversation_updated ON main_conversation_messages(session_id,created_at)')
            if 'enabled' in columns and db.execute('SELECT enabled FROM proactive_chat_state WHERE id=1').fetchone()[0]:
                self._proactive_session(db, create=True)
            # 补齐旧库的暂停原因，也恢复旧版 resume 错误清除的自动暂停标记。
            db.execute("""UPDATE proactive_chat_state SET paused=1,
                pause_reason=CASE WHEN unanswered_count>=2 THEN 'unanswered' ELSE 'manual' END
                WHERE pause_reason='none' AND (paused=1 OR unanswered_count>=2)""")

            chat_schema.finish_upgrade(db, upgrade)
            db.execute("""CREATE TABLE IF NOT EXISTS wechat_main_sessions (
                generation TEXT PRIMARY KEY, session_id INTEGER UNIQUE NOT NULL
                REFERENCES main_conversation_sessions(id) ON DELETE CASCADE)""")
            # 派生索引随对应摘要删除，不修改已有会话表的校验记录。
            db.execute("""CREATE TABLE IF NOT EXISTS work_practice_candidates (
                owner INTEGER, number INTEGER, version INTEGER, evidence TEXT NOT NULL,
                PRIMARY KEY(owner,number,version,evidence),
                FOREIGN KEY(owner,number,version) REFERENCES main_dream_versions(owner,number,version) ON DELETE CASCADE
            )""")

    def record_lookup(self, message, generation, detail):
        with self.store.session() as db:
            db.execute('INSERT INTO main_conversation_web_reads VALUES (?,?,?,?)',
                       (message, generation, self.clock().isoformat(), json.dumps(detail, ensure_ascii=False)))

    def lookups(self):
        with self.store.session() as db:
            rows = db.execute("""SELECT m.session_id, m.id, m.content, r.created_at, r.detail, g.message_id,
                EXISTS(SELECT 1 FROM main_conversation_handoff_records h, json_each(h.context_refs) j
                       WHERE h.source_session_id=m.session_id AND j.value='main_message:'||m.id) AS candidate
                FROM main_conversation_web_reads r JOIN main_conversation_messages m ON m.id=r.message
                LEFT JOIN main_conversation_generations g ON g.id=r.generation
                WHERE m.session_id=? ORDER BY m.id DESC LIMIT 50""", (self._current(db),))
            return [dict(json.loads(row['detail']), session_id=row['session_id'], question=row['content'],
                         message_id=row['id'], reply_id=row['message_id'], created_at=row['created_at'],
                         handoff_candidate=bool(row['candidate'])) for row in rows]

    @staticmethod
    def _check_refs(db, source, refs):
        for ref in refs:
            if not re.fullmatch(r'main_message:[1-9][0-9]{0,18}', ref) or not db.execute(
                    "SELECT 1 FROM main_conversation_messages WHERE session_id=? AND 'main_message:'||id=?",
                    (source, ref)).fetchone():
                raise StateConflict('只能引用这段聊天里的消息。')

    def create_handoff(self, *, goal, confirmed_requirements=(), open_questions=(), context_refs=(),
                       excluded_content=(), handoff_type='explicit_user_request', session_id=None, db=None):
        now = self.clock().isoformat()
        nested = db is not None
        with (nullcontext(db) if nested else self.store.session()) as db:
            if not nested:
                db.execute('BEGIN IMMEDIATE')
            source = session_id or self._current(db)
            if nested:
                old = db.execute("""SELECT * FROM main_conversation_handoff_records WHERE source_session_id=?
                    AND goal=? AND status IN ('draft','confirmed') ORDER BY id DESC LIMIT 1""", (source, goal)).fetchone()
                if old:
                    return self._handoff_row(old)
            self._check_refs(db, source, context_refs)
            if source is None or db.execute('SELECT 1 FROM main_conversation_sessions WHERE id=? AND archived=0', (source,)).fetchone() is None:
                raise StateConflict('主会话会话不存在或已归档。')
            cursor = db.execute('''INSERT INTO main_conversation_handoff_records(
                source_session_id,handoff_type,goal,confirmed_requirements,open_questions,
                context_refs,excluded_content,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (source, handoff_type, goal, json.dumps(list(confirmed_requirements), ensure_ascii=False),
                 json.dumps(list(open_questions), ensure_ascii=False), json.dumps(list(context_refs), ensure_ascii=False),
                 json.dumps(list(excluded_content), ensure_ascii=False), 'draft', now, now))
            return self.handoff(cursor.lastrowid, db=db)

    @staticmethod
    def _handoff_row(row):
        if row is None:
            return None
        item = dict(row, source_space='main', target_space='work', target_session_role='work_progress')
        for key in ('confirmed_requirements', 'open_questions', 'context_refs', 'excluded_content'):
            item[key] = json.loads(item[key])
        return item

    def handoff(self, handoff_id, *, db=None):
        context = nullcontext(db) if db is not None else self.store.session()
        with context as connection:
            row = connection.execute('SELECT * FROM main_conversation_handoff_records WHERE id=?', (handoff_id,)).fetchone()
            if row is None:
                raise KeyError(handoff_id)
            return self._handoff_row(row)

    def handoffs(self, *, session_id=None, status=None):
        with self.store.session() as db:
            clauses, params = [], []
            if session_id is not None:
                clauses.append('source_session_id=?'); params.append(session_id)
            if status is not None:
                clauses.append('status=?'); params.append(status)
            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            rows = db.execute('SELECT * FROM main_conversation_handoff_records' + where + ' ORDER BY id DESC', params)
            return [self._handoff_row(row) for row in rows]

    def update_handoff(self, handoff_id, *, status=None, target_task_id=None, revision=None, changes=None):
        now = self.clock().isoformat()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM main_conversation_handoff_records WHERE id=?', (handoff_id,)).fetchone()
            if current is None:
                raise KeyError(handoff_id)
            current_status = current['status']
            if revision and revision != current['updated_at']:
                raise StateConflict('交接内容有更新，请重新核对。')
            if current_status in {'declined', 'linked'}:
                raise StateConflict('这条交接已经结束。')
            if changes:
                self._check_refs(db, current['source_session_id'], changes['context_refs'])
                db.execute('''UPDATE main_conversation_handoff_records SET status='draft',goal=?,confirmed_requirements=?,
                    open_questions=?,context_refs=?,excluded_content=?,updated_at=? WHERE id=?''',
                    (changes['goal'], *(json.dumps(changes[key], ensure_ascii=False) for key in
                      ('confirmed_requirements','open_questions','context_refs','excluded_content')), now, handoff_id))
                return self.handoff(handoff_id, db=db)
            next_status = status or current_status
            if next_status not in {'draft', 'confirmed', 'declined', 'linked'}:
                raise StateConflict('交接状态无效。')
            if current_status in {'declined', 'linked'} and next_status != current_status:
                raise StateConflict('这条交接已经结束，不能再改变状态。')
            allowed = {
                'draft': {'draft', 'confirmed', 'declined'},
                'confirmed': {'confirmed', 'linked'},
                'declined': {'declined'},
                'linked': {'linked'},
            }
            if next_status not in allowed[current_status]:
                raise StateConflict('交接还没有确认，不能关联工作任务。')
            target = target_task_id if target_task_id is not None else current['target_task_id']
            if next_status == 'linked' and target is None:
                raise StateConflict('关联工作任务前必须提供任务编号。')
            if next_status != 'linked' and target_task_id is not None:
                raise StateConflict('只有已确认的交接才能关联工作任务。')
            db.execute('UPDATE main_conversation_handoff_records SET status=?,target_task_id=?,updated_at=? WHERE id=?',
                       (next_status, target, now, handoff_id))
            return self.handoff(handoff_id, db=db)

    def record_tool_event(self, generation_id, event):
        """Persist a compact, channel-neutral tool trace for the current conversation turn."""
        if not isinstance(generation_id, int) or not isinstance(event, dict):
            return
        tool = event.get('tool') or event.get('toolName') or event.get('name') or 'tool'
        phase = event.get('type') or ('completed' if 'status' in event else 'called')
        status = event.get('status')
        detail = json.dumps({key: value for key, value in event.items()
                             if key not in {'content', 'result', 'arguments', 'input'}},
                            ensure_ascii=False, default=str)[:4096]
        with self.store.session() as db:
            db.execute("""INSERT INTO main_conversation_tool_events
                (generation_id,tool,phase,status,detail,created_at) VALUES (?,?,?,?,?,?)""",
                       (generation_id, str(tool)[:120], str(phase)[:120],
                        str(status)[:40] if status is not None else None, detail, self.clock().isoformat()))

    def tool_events(self, generation_id=None, *, limit=100):
        query = """SELECT generation_id,tool,phase,status,detail,created_at
                   FROM main_conversation_tool_events"""
        args = []
        if generation_id is not None:
            query += ' WHERE generation_id=?'
            args.append(generation_id)
        query += ' ORDER BY id DESC LIMIT ?'
        args.append(max(1, min(int(limit), 500)))
        with self.store.session() as db:
            rows = db.execute(query, args).fetchall()
        return [dict(row) | {'detail': json.loads(row['detail'])} for row in rows]

    def get(self):
        with self.store.session() as db:
            db.execute('BEGIN')
            state = dict(db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone())
            today = self.clock().date().isoformat()
            if state['daily_date'] != today:
                state.update(daily_date=today, generated_count=0, sent_count=0)
            state['cost'] = {'status': 'unknown', 'amount': None}
            rows = [dict(row) for row in db.execute("SELECT * FROM model_calls WHERE kind='main_conversation' ORDER BY id")]
            state['usage'] = self.store.call_usage(rows)
            state['generations'] = [dict(row) for row in db.execute('SELECT * FROM main_conversation_generations ORDER BY id DESC LIMIT 32')]
            return state

    @staticmethod
    def _parse_clock(value):
        try:
            hour, minute = (int(part) for part in value.split(':', 1))
            if not 0 <= hour <= 23 or not 0 <= minute <= 59:
                raise ValueError
            return clock_time(hour, minute)
        except (AttributeError, TypeError, ValueError) as exc:
            raise StateConflict('主动聊天时间必须使用 HH:MM 格式') from exc

    def _window(self, row, now):
        start = self._parse_clock(row['awake_start'])
        end = self._parse_clock(row['awake_end'])
        current = now.timetz().replace(tzinfo=None)
        if start < end:
            awake = start <= current < end
            begin = now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
            finish = now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
            next_begin = begin if now < begin else begin + timedelta(days=1)
        elif start > end:
            awake = current >= start or current < end
            begin = now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
            finish = now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
            if now.time() < end:
                begin -= timedelta(days=1)
            else:
                finish += timedelta(days=1)
            next_begin = begin if now < begin else begin + timedelta(days=1)
        else:
            awake, begin, finish, next_begin = True, now.replace(hour=0, minute=0, second=0, microsecond=0), now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1), now
        return awake, begin, finish, next_begin

    def _due(self, now, minimum=None, maximum=None, row=None, consumed=None):
        if self._legacy_interval:
            if row is not None:
                minimum, maximum = row['min_hours'], row['max_hours']
            return (now + timedelta(hours=self.interval(minimum, maximum))).isoformat()
        row = row or {'awake_start': self.defaults.proactive_chat_awake_start, 'awake_end': self.defaults.proactive_chat_awake_end,
                      'daily_limit': self.defaults.proactive_chat_daily_limit, 'jitter_minutes': self.defaults.proactive_chat_jitter_minutes}
        awake, _, finish, next_begin = self._window(row, now)
        limit = max(0, int(row['daily_limit']))
        consumed = int(consumed or 0)
        if not awake:
            sleep_limit = max(0, int(row.get('sleep_limit', 0) if isinstance(row, dict) else row['sleep_limit']))
            sleep_sent = int(row.get('sleep_sent_count', 0) if isinstance(row, dict) else row['sleep_sent_count'])
            if sleep_sent >= sleep_limit:
                return next_begin.isoformat()
            target = now + timedelta(seconds=max(1.0, (next_begin - now).total_seconds()) / (sleep_limit - sleep_sent + 1))
            return target.isoformat()
        if limit <= consumed:
            return next_begin.isoformat()
        slots = limit - consumed
        target = now + timedelta(seconds=max(1.0, (finish - now).total_seconds()) / (slots + 1))
        jitter = int(row['jitter_minutes'] or 0)
        if jitter:
            target += timedelta(minutes=self.interval(-jitter, jitter) if self._legacy_interval else random.uniform(-jitter, jitter))
        if target < now:
            target = now
        return next_begin.isoformat() if target >= finish else target.isoformat()

    def configure(self, *, enabled=None, paused=None, daily_limit=None, awake_start=None, awake_end=None,
                  sleep_limit=None, min_idle_minutes=None, jitter_minutes=None, max_unanswered=None,
                  min_hours=None, max_hours=None):
        now = self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            keys = ('daily_limit', 'awake_start', 'awake_end', 'sleep_limit', 'min_idle_minutes', 'jitter_minutes', 'max_unanswered')
            values = {key: row[key] for key in keys}
            for key, value in {'daily_limit': daily_limit, 'awake_start': awake_start, 'awake_end': awake_end,
                               'sleep_limit': sleep_limit, 'min_idle_minutes': min_idle_minutes,
                               'jitter_minutes': jitter_minutes, 'max_unanswered': max_unanswered}.items():
                if value is not None:
                    values[key] = value
            self._parse_clock(values['awake_start'])
            self._parse_clock(values['awake_end'])
            if int(values['min_idle_minutes']) < 45 or int(values['daily_limit']) < 0 or int(values['sleep_limit']) < 0:
                raise StateConflict('主动聊天配置不合法：空闲时间至少 45 分钟，次数不能为负数')
            on = row['enabled'] if enabled is None else int(enabled)
            reason = row['pause_reason']
            if paused is True:
                reason = 'manual'
            elif paused is False:
                reason = 'none'
            stop = int(reason != 'none')
            if on:
                self._proactive_session(db, create=True)
            consumed = row['sent_count'] if row['daily_date'] == now.date().isoformat() else 0
            candidate = dict(row)
            candidate.update(values)
            query = """UPDATE proactive_chat_state SET enabled=?,paused=?,pause_reason=?,daily_limit=?,awake_start=?,awake_end=?,
                sleep_limit=?,min_idle_minutes=?,jitter_minutes=?,max_unanswered=?,next_due_at=?,activity_at=?,
                unanswered_count=CASE WHEN ? THEN 0 ELSE unanswered_count END,
                activity_revision=activity_revision+CASE WHEN generation_status='generating' AND
                (SELECT source FROM main_conversation_generations ORDER BY id DESC LIMIT 1)='proactive' THEN 1 ELSE 0 END,
                last_user_at=COALESCE(last_user_at,?),updated_at=? WHERE id=1"""
            db.execute(query, (on, stop, reason, int(values['daily_limit']), values['awake_start'], values['awake_end'], int(values['sleep_limit']),
                int(values['min_idle_minutes']), int(values['jitter_minutes']), int(values['max_unanswered']),
                self._due(now, row=candidate, consumed=consumed), now.isoformat(), paused is False,
                now.isoformat(), now.isoformat()))
        return self.get()

    def observe_tick(self, monotonic=None, *, boottime=None):
        read_system_clocks = monotonic is None
        before = time.monotonic() if read_system_clocks else monotonic
        if read_system_clocks and hasattr(time, 'CLOCK_BOOTTIME'):
            boottime = time.clock_gettime(time.CLOCK_BOOTTIME)
        reading = boottime if boottime is not None else self.clock().timestamp()
        after = time.monotonic() if read_system_clocks else before
        previous = self._last_tick
        has_boottime = boottime is not None
        tolerance = 1 if has_boottime else 30
        # 两次单调时钟读数给出差值范围，排除两次系统调用之间的进程调度延迟。
        lower, upper = reading - after, reading - before
        same_clock = previous is not None and previous[1] == has_boottime
        resumed = same_clock and lower - previous[0] > tolerance
        if resumed:
            self.restart(after_suspend=True)
        if resumed or not same_clock or after - before <= tolerance:
            self._last_tick = (upper, has_boottime)
        return resumed

    def restart(self, *, after_suspend=False):
        now = self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if not after_suspend:
                db.execute("UPDATE main_dream_queue SET status='uncertain' WHERE status='running'")
            interrupted = db.execute("""UPDATE main_conversation_generations SET status='interrupted',error=?
                WHERE status='generating' AND (NOT ? OR source='proactive') RETURNING id,source,started_at""",
                                     ('system_resumed' if after_suspend else 'service_stopped', after_suspend)).fetchall()
            for generation in interrupted:
                self._release_unstarted(db, generation)
            status = row['generation_status'] if after_suspend and not interrupted else 'idle'
            db.execute('''UPDATE proactive_chat_state SET generation_status=?,next_due_at=?,
                activity_at=?,activity_revision=activity_revision+?,updated_at=? WHERE id=1''',
                       (status, self._due(now, row=row, consumed=(row['sent_count'] if row['daily_date'] == now.date().isoformat() else 0)), now.isoformat(),
                        int(not after_suspend), now.isoformat()))

    def invalidate_generation(self):
        with self.store.session() as db:
            db.execute('UPDATE proactive_chat_state SET activity_revision=activity_revision+1 WHERE id=1')

    def user_activity(self, *, now=None, content=None, proactive_only=False, proactive_session=False, image_count=0,
                      create_proactive_session=False, session_id=None, work_selection=None, answer_to=None, batch=None):
        now = now or self.clock()
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            replied = proactive_session and content is not None
            db.execute('''UPDATE proactive_chat_state SET last_user_at=?,activity_at=?,
                unanswered_count=CASE WHEN ? THEN 0 ELSE unanswered_count END,
                activity_revision=activity_revision+CASE WHEN ? AND EXISTS (
                    SELECT 1 FROM main_conversation_generations WHERE status='generating' AND source='reply'
                ) THEN 0 ELSE 1 END,
                paused=CASE WHEN ? AND pause_reason='unanswered' THEN 0 ELSE paused END,
                pause_reason=CASE WHEN ? AND pause_reason='unanswered' THEN 'none' ELSE pause_reason END,
                next_due_at=?,updated_at=? WHERE id=1''',
                       (now.isoformat(), now.isoformat(), replied, proactive_only, replied, replied,
                        self._due(now, row=row, consumed=(row['sent_count'] if row['daily_date'] == now.date().isoformat() else 0)), now.isoformat()))
            if content is not None:
                if proactive_session and create_proactive_session:
                    self._proactive_session(db, create=True)
                changes = []
                if batch:
                    plan = work_items.batch_plan(db, self._current(db), content)
                    if not plan or plan['stamp'] != batch['stamp'] or not 1 <= batch['number'] <= len(plan['works']):
                        raise StateConflict('会话或工作清单已变化，请再发一次原话。')
                    if batch['number'] < len(plan['works']):
                        owner = self._active_session(db)
                        chosen = plan['works'][batch['number']-1]
                        requests = [part for part in plan['works'][:-1] if part != chosen] + [chosen]
                        for part in requests:
                            title = re.split(r'[，,。\n]', part['title'], 1)[0][:32] or part['title'][:32]
                            if db.execute('SELECT 1 FROM main_work_items WHERE owner=? AND title=?', (owner, title)).fetchone():
                                title += f"（{row['last_message_id'] + len(changes) + 1}）"
                            item = work_items.update(db, owner, 'start', title)
                            text = part['title']
                            if part == chosen and batch['note'].strip():
                                text += '\n补充要求：' + batch['note'].strip()
                            self._append_message(db, 'user', 'user', text, now.isoformat(), work_number=item['number'])
                            if part != chosen:
                                item = work_items.update(db, owner, 'hold', '\n待处理', number=item['number'])
                            changes.append(item)
                        return changes
                    if batch['note'].strip():
                        content += '\n补充要求：' + batch['note'].strip()
                if answer_to is not None:
                    owner = self._proactive_session(db) if proactive_session else session_id or self._current(db)
                    self._validate_question(db, owner, answer_to, local=not proactive_session and session_id is None)
                message = self._append_message(db, 'user', 'user', content, now.isoformat(),
                                               proactive_session=proactive_session, image_count=image_count,
                                               session_id=session_id, work_changes=changes, work_selection=work_selection)
                if answer_to is not None and not proactive_session:
                    db.execute('INSERT INTO main_question_answers VALUES (?,?)', (message, answer_to))
                if answer_to is not None and session_id is not None and not proactive_session:
                    db.execute('''INSERT INTO main_shared_questions(message,number)
                        SELECT ?,number FROM main_shared_questions WHERE message=(SELECT max(id)
                        FROM main_conversation_messages WHERE session_id=? AND id<?)''', (message, session_id, answer_to))
                return changes

    @staticmethod
    def _validate_question(db, owner, answer_to, *, local):
        last = db.execute('''SELECT id,source,content FROM main_conversation_messages
            WHERE session_id=? ORDER BY id DESC LIMIT 1''', (owner,)).fetchone()
        if (not last or last['id'] != answer_to or last['source'] not in ('reply', 'proactive')
                or not model_question(last['content'])):
            raise StaleQuestion()
        if local:
            work = db.execute('SELECT number FROM main_work_members WHERE message=?', (answer_to,)).fetchone()
            if (work[0] if work else 0) != work_items.focus(db, owner):
                raise StaleQuestion()

    def wechat_main(self, generation, *, create=False):
        # 微信绑定的 session 是入口自己的锚点。电脑切换当前 session
        # 不会改变它；只有微信端显式切换或绑定时才更新。
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE' if create else 'BEGIN')
            row = db.execute('''SELECT coalesce(b.main_session_id,w.session_id) AS session_id
                FROM wechat_private_binding b LEFT JOIN wechat_main_sessions w ON w.generation=b.generation
                WHERE b.generation=? AND b.active=1''', (generation,)).fetchone()
            if row and row[0] is not None:
                return row[0]
            if not create:
                return None
            session = self._active_session(db)
            db.execute('INSERT OR REPLACE INTO wechat_main_sessions VALUES (?,?)', (generation, session))
            db.execute('''UPDATE wechat_private_binding SET main_session_id=?,selection=?
                          WHERE generation=? AND active=1''', (session, f'main:{session}', generation))
            return session

    def active_session_id(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._active_session(db)

    def require_main_session(self, session_id, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as connection:
            if connection.execute('''SELECT 1 FROM main_conversation_sessions WHERE id=? AND archived=0
                AND id IS NOT (SELECT proactive_session_id FROM proactive_chat_state WHERE id=1)''',
                                  (session_id,)).fetchone() is None:
                raise StateConflict('共享的总会话已归档或删除，请在电脑端重新共享')

    @staticmethod
    def _active_session(db):
        session_id = db.execute('SELECT session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
        if session_id is None:
            session_id = db.execute('INSERT INTO main_conversation_sessions DEFAULT VALUES RETURNING id').fetchone()[0]
            db.execute('UPDATE proactive_chat_state SET session_id=? WHERE id=1', (session_id,))
        return session_id

    @staticmethod
    def _proactive_session(db, *, create=False):
        session_id = db.execute('SELECT proactive_session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
        if session_id is None and create:
            session_id = db.execute('INSERT INTO main_conversation_sessions DEFAULT VALUES RETURNING id').fetchone()[0]
            db.execute('UPDATE proactive_chat_state SET proactive_session_id=? WHERE id=1', (session_id,))
        return session_id

    def proactive_session(self):
        with self.store.session() as db:
            row = db.execute('''SELECT proactive_session_id AS id,
                EXISTS(SELECT 1 FROM main_conversation_messages m WHERE m.session_id=s.proactive_session_id
                    AND m.source='proactive' AND m.id>s.proactive_read_through) AS unread
                FROM proactive_chat_state s WHERE id=1''').fetchone()
            return dict(row) | {'unread': bool(row['unread'])}

    def proactive_read(self, session_id, through):
        with self.store.session() as db:
            if db.execute('''UPDATE proactive_chat_state SET proactive_read_through=max(proactive_read_through,?)
                WHERE id=1 AND proactive_session_id=? AND EXISTS (
                    SELECT 1 FROM main_conversation_messages WHERE id=? AND session_id=? AND source='proactive')''',
                          (through, session_id, through, session_id)).rowcount != 1:
                raise KeyError(through)

    def record_control_history(self, prompt, result, *, session_id=None, proactive_session=False, now=None):
        """将控制回执写入原会话，不为主动消息建立工作索引。"""
        now = now or self.clock()
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            db.execute("""UPDATE proactive_chat_state SET last_user_at=?,activity_at=?,
                activity_revision=activity_revision+1,
                paused=CASE WHEN pause_reason='unanswered' THEN 0 ELSE paused END,
                pause_reason=CASE WHEN pause_reason='unanswered' THEN 'none' ELSE pause_reason END,
                next_due_at=?,updated_at=? WHERE id=1""",
                       (now.isoformat(), now.isoformat(),
                        self._due(now, row=row, consumed=(row['sent_count'] if row['daily_date'] == now.date().isoformat() else 0)),
                        now.isoformat()))
            owner = session_id or self._active_session(db)
            if proactive_session and owner != self._proactive_session(db):
                raise StateConflict('主动消息会话已变化。')
            destination = {'proactive_session': True} if proactive_session else {'session_id': owner}
            user_id = self._append_message(db, 'user', 'user', prompt, now.isoformat(), **destination)
            reply_id = self._append_message(db, 'assistant', 'reply', result, now.isoformat(), **destination)
            return {'user_message_id': user_id, 'reply_message_id': reply_id, 'session_id': owner}

    def record_reply_failure(self, result, *, session_id=None, proactive_session=False, now=None):
        """将本轮未生成回复的可见结果写回原会话，避免跨入口只看到用户消息。

        失败回执不是模型回答，也不参与工作路由；它只是把失败边界
        同步到所有共享该 session 的入口，便于用户知道这一轮已经结束。
        """
        now = now or self.clock()
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            destination = {'proactive_session': True} if proactive_session else {'session_id': session_id}
            reply_id = self._append_message(db, 'assistant', 'reply', result, now.isoformat(), **destination)
            return reply_id

    def _append_message(self, db, role, source, content, now, *, proactive_session=False, image_count=0,
                        session_id=None, work_changes=None, work_selection=None, work_number=None):
        local_chat = session_id is None and not proactive_session
        if session_id is not None:
            self.require_main_session(session_id, db=db)
        else:
            session_id = self._proactive_session(db) if proactive_session else self._active_session(db)
        if session_id is None:
            raise StateConflict('主动聊天会话不存在')
        message_id = db.execute('''UPDATE proactive_chat_state SET last_message_id=last_message_id+1
            WHERE id=1 RETURNING last_message_id''').fetchone()[0]
        db.execute('''INSERT INTO main_conversation_messages(id,role,source,content,created_at,session_id,image_count)
            VALUES (?,?,?,?,?,?,?)''', (message_id, role, source, content, now, session_id, image_count))
        if not proactive_session:
            db.execute('INSERT INTO main_work_index VALUES (?,?)', (message_id, classify(role, content)))
        if local_chat and work_number is not None:
            db.execute('INSERT INTO main_work_members VALUES (?,?)', (message_id, work_number))
            work_dreams.touch(db, session_id, work_number)
        elif local_chat:
            changes = work_items.attach(db, session_id, message_id, role, content, work_selection)
            if number := work_items.focus(db, session_id):
                work_dreams.touch(db, session_id, number)
            if work_changes is not None:
                work_changes.extend(changes)
        elif work_selection and not proactive_session:
            plan = work_items.recall_plan(db, session_id, work_selection.get('original', content), appended=True, shared=True)
            if (not plan or plan['stamp'] != work_selection['stamp'] or
                    work_selection['number'] not in {item['number'] for item in plan['works']}):
                raise StateConflict('工作清单已变化，请重新提问。')
            db.execute('INSERT INTO main_shared_questions VALUES (?,?)', (message_id, work_selection['number']))
        return message_id

    def shared_history(self, session_id, history):
        # 手机选中的问题只读取共享会话中的原话，不读取电脑的接续摘要、资料或记忆。
        with self.store.session() as db:
            question = db.execute('SELECT number FROM main_shared_questions WHERE message=?', (history[-1]['id'],)).fetchone()
            if not question:
                return history
            # 仅接续相邻且属于同一工作的微信问答，仍保持 64 条历史上限。
            messages = {row[0] for row in db.execute('''SELECT message FROM main_shared_questions
                WHERE number=? AND message BETWEEN ? AND ?''', (question[0], history[0]['id'], history[-1]['id']))}
            start = len(history) - 1
            while start >= 2 and history[start-1]['source'] == 'reply' and history[start-2]['id'] in messages:
                start -= 2
            thread = history[start:]
            rows = db.execute("""SELECT m.id,m.role,m.source,substr(m.content,coalesce(s.start,0)+1) AS content
                FROM main_conversation_messages m JOIN main_work_members w ON w.message=m.id
                LEFT JOIN main_work_segments s ON s.message=m.id
                LEFT JOIN main_work_changes c ON c.message=m.id AND c.owner=m.session_id
                WHERE m.session_id=? AND w.number=? AND m.source IN ('user','reply') AND c.message IS NULL
                ORDER BY m.id DESC LIMIT ?""", (session_id, question[0], 64 - len(thread)))
            return list(reversed([dict(row) for row in rows])) + thread

    def _ready(self, row, now, count):
        if self._legacy_interval:
            return (row['enabled'] and not row['paused'] and row['unanswered_count'] < 2 and count < 3
                    and row['generation_status'] != 'generating'
                    and row['next_due_at'] and datetime.fromisoformat(row['next_due_at']) <= now
                    and row['last_user_at'] and datetime.fromisoformat(row['last_user_at']) <= now - timedelta(minutes=30))
        awake, _, _, _ = self._window(row, now)
        sleep_allowed = (not awake and row['sleep_sent_count'] < row['sleep_limit'])
        return (row['enabled'] and not row['paused'] and row['unanswered_count'] < row['max_unanswered']
                and count < row['daily_limit'] and row['generation_status'] != 'generating' and (awake or sleep_allowed)
                and row['next_due_at'] and datetime.fromisoformat(row['next_due_at']) <= now
                and row['last_user_at'] and datetime.fromisoformat(row['last_user_at']) <= now - timedelta(minutes=row['min_idle_minutes']))

    def ready(self):
        now = self.clock()
        with self.store.session() as db:
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
        count = row['generated_count'] if row['daily_date'] == now.date().isoformat() else 0
        return self._ready(row, now, count)

    def reserve(self, *, now=None, has_runnable_work=False, source='proactive'):
        now = now or self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if row['generation_status'] == 'generating':
                return None
            count = row['generated_count'] if row['daily_date'] == now.date().isoformat() else 0
            sent = row['sent_count'] if row['daily_date'] == now.date().isoformat() else 0
            if source == 'proactive':
                if not self._legacy_interval:
                    awake, _, _, _ = self._window(row, now)
                    sleep_allowed = (not awake and row['sleep_sent_count'] < row['sleep_limit'])
                    due_at = datetime.fromisoformat(row['next_due_at']) if row['next_due_at'] else None
                    # 服务停机或睡眠期间错过的计划不补发；恢复后只建立今天的一个新候选时间。
                    awake_start = self._parse_clock(row['awake_start'])
                    woke_without_a_slot = (due_at is not None and due_at.time().replace(second=0, microsecond=0) == awake_start
                                           and due_at <= now and row['last_user_at']
                                           and datetime.fromisoformat(row['last_user_at']).date() < now.date())
                    if (not awake and not sleep_allowed) or due_at is None or due_at.date() != now.date() or woke_without_a_slot:
                        next_due = self._due(now, row=row, consumed=sent)
                        db.execute('UPDATE proactive_chat_state SET next_due_at=?,updated_at=? WHERE id=1',
                                   (next_due, now.isoformat()))
                        return None
                if not self._ready(row, now, count):
                    return None
                if has_runnable_work:
                    db.execute('UPDATE proactive_chat_state SET next_due_at=?,updated_at=? WHERE id=1',
                               (self._due(now, row=row, consumed=sent + int(source == 'proactive')), now.isoformat()))
            if has_runnable_work:
                return None
            generation = db.execute('''INSERT INTO main_conversation_generations(source,status,activity_at,started_at,activity_revision)
                VALUES (?,'generating',?,?,?) RETURNING id''', (source, row['activity_at'], now.isoformat(), row['activity_revision'])).fetchone()[0]
            db.execute('''UPDATE proactive_chat_state SET generation_status='generating',daily_date=?,
                generated_count=?,sent_count=?,last_generated_at=?,next_due_at=?,updated_at=? WHERE id=1''',
                       (now.date().isoformat(), count + int(source == 'proactive'), sent, now.isoformat(),
                        self._due(now, row=row, consumed=sent + int(source == 'proactive')), now.isoformat()))
            return generation

    def validate(self, generation, *, has_runnable_work=False):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM main_conversation_generations WHERE id=?', (generation,)).fetchone()
            state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if row is None or row['status'] != 'generating':
                raise StateConflict('聊天生成已终止')
            if (state['activity_revision'] != row['activity_revision'] or has_runnable_work
                    or row['source'] == 'proactive' and (not state['enabled'] or state['paused'])):
                raise StateConflict('聊天触发条件已变化')

    def last_proactive_interests(self):
        with self.store.session() as db:
            owner = self._proactive_session(db)
            if not owner or work_dreams.excluded(db, owner):
                return set()
            row = db.execute("""SELECT r.memory_ids, r.diagnostics FROM main_conversation_messages m
                LEFT JOIN main_conversation_memory_recall r ON r.message=m.id WHERE m.session_id=?
                AND m.source='proactive' ORDER BY m.id DESC LIMIT 1""", (owner,)).fetchone()
            if not row or not row['memory_ids']:
                return set()
            reasons = json.loads(row['diagnostics'] or '{}').get('sent_reasons', [])
            return {n for n, reason in zip(json.loads(row['memory_ids']), reasons) if reason == 'interest'}

    def recent_matches(self, cutoff, session_id=None, *, proactive=False):
        """只看同会话同渠道最近的直接匹配，不让自动附带的条目自我强化。"""
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._proactive_session(db) if proactive else session_id or self._current(db)
            channel = 'proactive' if proactive else 'wechat' if session_id else None
            if not owner or work_dreams.excluded(db, owner):
                return set()
            rows = db.execute("""SELECT r.memory_ids,r.diagnostics FROM (
                SELECT id,created_at FROM main_conversation_messages WHERE session_id=? ORDER BY id DESC LIMIT 256
                ) m JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE unixepoch(m.created_at) BETWEEN ? AND ?""", (owner, cutoff, self.clock().timestamp()))
            matches = set()
            for row in rows:
                stats = json.loads(row['diagnostics'] or '{}')
                if stats.get('channel') != channel:
                    continue
                matches.update(number for number, reason in zip(json.loads(row['memory_ids']), stats.get('sent_reasons', []))
                               if reason in ('exact', 'keyword'))
            return matches

    def recall_dependencies(self, messages):
        if not messages:
            return {}
        with self.store.session() as db:
            rows = db.execute("""SELECT m.id AS message,r.memory_ids,r.diagnostics FROM main_conversation_messages m
                LEFT JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE m.id IN (SELECT value FROM json_each(?)) AND (r.message IS NOT NULL OR
                    (m.role='assistant' AND m.source IN ('reply','proactive') AND m.id<=?))""",
                (json.dumps(sorted(messages)), work_dreams.legacy_through(db)))
            dependencies = {}
            for row in rows:
                if row['memory_ids'] is None:
                    dependencies[row['message']] = None
                    continue
                ids = set(json.loads(row['memory_ids']))
                ids.update(json.loads(row['diagnostics'] or '{}').get('history_memory_ids', []))
                if ids:
                    dependencies[row['message']] = ids
            return dependencies

    def last_recall(self):
        with self.store.session() as db:
            row = db.execute("""SELECT r.* FROM main_conversation_messages m
                LEFT JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE m.session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)
                AND m.role='assistant' ORDER BY m.id DESC LIMIT 1""").fetchone()
            if row and row['message'] is not None:
                diagnostics = json.loads(row['diagnostics'] or '{}')
                if diagnostics.get('channel') == 'wechat':
                    return None
                if inherited := diagnostics.pop('history_memory_ids', []):
                    diagnostics['history_count'] = len(inherited)
                return dict(row) | {'memory_ids': json.loads(row['memory_ids']), 'diagnostics': diagnostics}

    def transfer_topic(self, generation, message, *, session_id=None):
        # 只移动本轮用户消息。主动历史、模型的私聊回复与记忆不进入主会话。
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            owner = session_id or self._active_session(db)
            self.require_main_session(owner, db=db)
            changed = db.execute("""UPDATE main_conversation_generations SET status='completed',message_id=?
                WHERE id=? AND status='generating' AND source='reply' AND activity_revision=(
                    SELECT activity_revision FROM proactive_chat_state WHERE id=1)""", (message, generation))
            if not changed.rowcount or not db.execute("""UPDATE main_conversation_messages SET session_id=?
                    WHERE id=? AND role='user' AND session_id=? AND id=(
                    SELECT last_message_id FROM proactive_chat_state WHERE id=1)""",
                    (owner, message, self._proactive_session(db))).rowcount:
                raise StateConflict('话题已变化，请查看最新消息。')
            db.execute('INSERT INTO main_work_index VALUES (?,?)', (message, classify('user',
                db.execute('SELECT content FROM main_conversation_messages WHERE id=?', (message,)).fetchone()[0])))
            db.execute("UPDATE proactive_chat_state SET generation_status='idle' WHERE id=1")
        return message

    def complete(self, generation, text, *, recall=None, work_route=False, proactive_session=False, session_id=None, draft_base=None, handoff=None):
        completed_at = self.clock()
        now = completed_at.isoformat()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM main_conversation_generations WHERE id=?', (generation,)).fetchone()
            state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if (row is None or row['status'] != 'generating' or state['activity_revision'] != row['activity_revision']
                    or row['source'] == 'proactive' and (not state['enabled'] or state['paused'])):
                raise StateConflict('聊天生成已过期，不发送原定消息')
            if handoff is not None:
                owner = self._proactive_session(db) if proactive_session else session_id or self._current(db)
                request = db.execute("""SELECT id,content FROM main_conversation_messages WHERE session_id=?
                    AND role='user' ORDER BY id DESC LIMIT 1""", (owner,)).fetchone()
                if not request:
                    raise StateConflict('没有可核对的交办原文。')
                item = self.create_handoff(goal=request['content'], session_id=owner, db=db,
                    context_refs=[f"main_message:{request['id']}"])
                handoff.update(item)
                text = (f"交办草稿 #{item['id']} 已保存，尚未执行。" if item['status'] == 'draft' else
                        f"交办摘要 #{item['id']} 已确认，尚未执行。")
                if item['status'] == 'draft':
                    text += (f"回复“确认交接 {item['id']}”继续进入受控工作流程，"
                             f"或回复“继续讨论 {item['id']}”补充需求。")
            source = 'work_route' if work_route else row['source']
            message_id = self._append_message(db, 'assistant', source, text, now,
                                              proactive_session=proactive_session or source == 'proactive', session_id=session_id)
            if recall is not None:
                db.execute('''INSERT INTO main_conversation_memory_recall(message,available,selected,memory_ids,estimated_tokens,diagnostics)
                    VALUES (?,?,?,?,?,?)''', (message_id, recall['available'], recall['selected'],
                                           json.dumps(recall['memory_ids']), recall['estimated_tokens'],
                                           json.dumps(recall.get('diagnostics', {}))))
            if source == 'reply' and not proactive_session and session_id is None and handoff is None and not model_question(text):
                owner = self._current(db)
                request = db.execute("SELECT content FROM main_conversation_messages WHERE session_id=? AND role='user' ORDER BY id DESC LIMIT 1", (owner,)).fetchone()
                if draft_base:
                    versions = work_outputs.drafts(db, owner)
                    base = next((v for v in versions if v['id'] == draft_base), None)
                    if not base:
                        raise StateConflict('原稿已经移除或工作已切换，请重新选择。')
                    latest = max(v['version'] for v in versions if v['root'] == base['root'])
                    db.execute('INSERT INTO main_work_drafts VALUES (?,?,?,?)', (message_id, base['root'], draft_base, latest + 1))
                elif request and draft_request(request[0]):
                    db.execute('INSERT INTO main_work_drafts VALUES (?,?,NULL,1)', (message_id, message_id))
            db.execute("UPDATE main_conversation_generations SET status='completed',message_id=? WHERE id=?", (message_id, generation))
            proactive = row['source'] == 'proactive'
            same_day = state['daily_date'] == completed_at.date().isoformat()
            generated = state['generated_count'] if same_day else 0
            sent = state['sent_count'] if same_day else 0
            next_due = (self._due(completed_at, row=state, consumed=sent + int(proactive))
                        if proactive else state['next_due_at'])
            sleep_sent = state['sleep_sent_count'] if same_day else 0
            sleep_sent += int(proactive and not self._window(state, completed_at)[0])
            db.execute('''UPDATE proactive_chat_state SET generation_status='idle',daily_date=?,generated_count=?,sent_count=?,sleep_sent_count=?,
                next_due_at=?, unanswered_count=unanswered_count+?,
                paused=CASE WHEN unanswered_count+?>=max_unanswered THEN 1 ELSE paused END,
                pause_reason=CASE WHEN unanswered_count+?>=max_unanswered THEN 'unanswered' ELSE pause_reason END,
                updated_at=? WHERE id=1''', (completed_at.date().isoformat(), generated, sent + int(proactive),
                                           sleep_sent, next_due, int(proactive), int(proactive), int(proactive), now))
            return message_id

    def fail(self, generation, reason, *, release_unstarted=False, db=None):
        status = 'interrupted' if reason == 'interrupted' else 'failed'
        with (self.store.session() if db is None else nullcontext(db)) as connection:
            if db is None:
                connection.execute('BEGIN IMMEDIATE')
            row = connection.execute("""UPDATE main_conversation_generations SET status=?,error=?
                WHERE id=? AND status='generating' RETURNING id,source,started_at""", (status, reason, generation)).fetchone()
            if row is not None:
                connection.execute("UPDATE proactive_chat_state SET generation_status='idle' WHERE id=1")
                if release_unstarted:
                    self._release_unstarted(connection, row)

    @staticmethod
    def _release_unstarted(db, generation):
        if generation['source'] != 'proactive':
            return
        dispatched = db.execute("SELECT 1 FROM model_calls WHERE kind='main_conversation' AND owner=? LIMIT 1",
                                (generation['id'],)).fetchone()
        if dispatched is None:
            day = datetime.fromisoformat(generation['started_at']).date().isoformat()
            db.execute("UPDATE proactive_chat_state SET generated_count=generated_count-1 WHERE id=1 AND daily_date=?",
                       (day,))

    def reply_usage(self, message_id):
        with self.store.session() as db:
            generation = db.execute("SELECT id FROM main_conversation_generations WHERE message_id=? AND source='reply'",
                                    (message_id,)).fetchone()
            return self.store.usage(db, 'main_conversation', generation['id'] if generation else None, reveal=False)

    def session_model(self, session_id=None):
        with self.store.session() as db:
            row = db.execute('''SELECT model_selection FROM main_conversation_sessions WHERE id=coalesce(?,
                (SELECT session_id FROM proactive_chat_state WHERE id=1))''', (session_id,)).fetchone()
            return json.loads(row[0]) if row is not None and row[0] else None

    def set_session_model(self, selection):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self._set_session_model(db, self._active_session(db), selection)
            db.execute('UPDATE proactive_chat_state SET activity_revision=activity_revision+1 WHERE id=1')

    @staticmethod
    def _set_session_model(db, session_id, selection):
        db.execute('UPDATE main_conversation_sessions SET model_selection=? WHERE id=?', (json.dumps(selection), session_id))

    def change_session(self, action, session_id=None, *, selection=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
            if action == 'open':
                if session_id == self._proactive_session(db) or db.execute(
                        'UPDATE main_conversation_sessions SET archived=0 WHERE id=?', (session_id,)).rowcount != 1:
                    raise KeyError(session_id)
                if selection is not None:
                    self._set_session_model(db, session_id, selection)
            else:
                session_id = None
                if current is not None and action == 'archive':
                    if db.execute('SELECT 1 FROM wechat_main_sessions WHERE session_id=?', (current,)).fetchone():
                        raise StateConflict('微信仍绑定当前会话，请先在微信端切换会话后再归档。')
                    db.execute('UPDATE main_conversation_sessions SET archived=1 WHERE id=?', (current,))
                elif current is not None and action == 'delete':
                    if db.execute('SELECT 1 FROM wechat_main_sessions WHERE session_id=?', (current,)).fetchone():
                        raise StateConflict('微信仍绑定当前会话，请先在微信端切换会话后再删除。')
                    self._delete_session(db, current)
            db.execute('''UPDATE proactive_chat_state SET session_id=?,activity_revision=activity_revision+1,
                updated_at=? WHERE id=1''', (session_id, self.clock().isoformat()))

    @staticmethod
    def _delete_session(db, session_id):
        db.execute('PRAGMA secure_delete=ON')
        db.execute('''UPDATE main_conversation_generations SET message_id=NULL,error=NULL
            WHERE message_id IN (SELECT id FROM main_conversation_messages WHERE session_id=?)''', (session_id,))
        db.execute('DELETE FROM main_conversation_messages WHERE session_id=?', (session_id,))
        db.execute('DELETE FROM main_conversation_sessions WHERE id=?', (session_id,))

    def delete_proactive_session(self, session_id):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if session_id != self._proactive_session(db):
                raise KeyError(session_id)
            self._delete_session(db, session_id)
            db.execute('''UPDATE proactive_chat_state SET proactive_session_id=NULL,proactive_read_through=0,
                enabled=0,paused=0,pause_reason='none',unanswered_count=0,next_due_at=NULL,
                activity_revision=activity_revision+1,updated_at=? WHERE id=1''', (self.clock().isoformat(),))

    def delete_conversation(self):
        self.change_session('delete')

    def sessions(self, *, archived=False):
        with self.store.session() as db:
            return [dict(row) for row in db.execute("""SELECT s.id,
                (SELECT max(created_at) FROM main_conversation_messages WHERE session_id=s.id) AS updated_at,
                coalesce((SELECT substr(content,1,80) FROM main_conversation_messages
                          WHERE session_id=s.id AND role='user' ORDER BY id LIMIT 1),
                         (SELECT substr(content,1,80) FROM main_conversation_messages
                          WHERE session_id=s.id ORDER BY id LIMIT 1)) AS title
                FROM main_conversation_sessions s
                WHERE s.archived=? AND s.id IS NOT (SELECT proactive_session_id FROM proactive_chat_state WHERE id=1)
                  AND EXISTS (SELECT 1 FROM main_conversation_messages WHERE session_id=s.id)
                ORDER BY updated_at DESC,s.id DESC""", (archived,))]

    def current_session_title(self):
        with self.store.session() as db:
            row = db.execute("""SELECT coalesce(
                (SELECT substr(content,1,80) FROM main_conversation_messages
                 WHERE main_conversation_messages.session_id=s.session_id AND role='user' ORDER BY id LIMIT 1),
                (SELECT substr(content,1,80) FROM main_conversation_messages
                 WHERE main_conversation_messages.session_id=s.session_id ORDER BY id LIMIT 1))
                FROM proactive_chat_state s WHERE s.id=1""").fetchone()
            return row[0] if row else None

    def work_link(self, reply=None):
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._current(db)
            number = work_items.focus(db, owner)
            return {'owner': owner or 0, 'number': number, 'reply': reply}

    def link_input(self, link):
        def record(db, task_id, session_id, input_id):
            owner = self._current(db)
            if (owner or 0) != link.owner or work_items.focus(db, owner) != link.number:
                raise StateConflict('当前工作已切换，请确认要接着做哪件事，再发一次。')
            text = f'已交办任务 #{task_id}。可以问“这项工作做得怎么样了？”'
            if link.reply:
                member = db.execute('SELECT number FROM main_work_members WHERE message=?', (link.reply,)).fetchone()
                if (member[0] if member else 0) != link.number:
                    raise StateConflict('交办消息来自另一项工作。请先切回原来的工作。')
                if not self.record_work_receipt(link.reply, text, db=db, task_id=task_id, input_id=input_id):
                    raise StateConflict('这次交办已经处理过，或会话已切换。请先查看工作进度。')
            else:
                if not link.number:
                    owner = self._active_session(db)
                    work_items.update(db, owner, 'start', f'交办任务 #{task_id}')
                receipt = self._append_message(db, 'assistant', 'work_receipt', text, self.clock().isoformat())
                db.execute('INSERT INTO main_work_tasks VALUES (?,?,?)', (receipt, task_id, input_id))
        return record

    def record_work_receipt(self, message_id, text, *, db=None, task_id=None, input_id=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            updated = db.execute("""UPDATE main_conversation_messages SET source='work_receipt', content=?
                WHERE id=? AND source='work_route'
                AND session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)""", (text, message_id))
            if updated.rowcount and task_id:
                db.execute('INSERT INTO main_work_tasks VALUES (?,?,?)', (message_id, task_id, input_id))
            return updated.rowcount == 1

    def message(self, message_id):
        with self.store.session() as db:
            row = db.execute('''SELECT id,role,source,content,created_at,image_count FROM main_conversation_messages
                WHERE id=? AND session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)''', (message_id,)).fetchone()
            return dict(row) if row is not None else None

    def messages(self, *, limit=None, session_id=None, proactive_session=False):
        with self.store.session() as db:
            if proactive_session:
                session_id = self._proactive_session(db) or 0
            elif session_id is not None and session_id == self._proactive_session(db):
                raise KeyError(session_id)
            visible = """SELECT id,role,source,content,created_at,image_count FROM main_conversation_messages
                WHERE session_id=coalesce(?,(SELECT session_id FROM proactive_chat_state WHERE id=1))"""
            if limit is None:
                return [dict(row) for row in db.execute(visible + ' ORDER BY id', (session_id,))]
            return list(reversed([dict(row) for row in db.execute(visible + ' ORDER BY id DESC LIMIT ?', (session_id, limit))]))

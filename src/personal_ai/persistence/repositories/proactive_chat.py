"""主会话、主动生成额度及可恢复触发状态。"""

from contextlib import nullcontext
from datetime import datetime, timedelta
import json
import random
import re
import time
from datetime import time as clock_time

from ...config import settings
from ...domain.public_lookup import access_command, lookup_turn
from ...domain.proactivity import asks_proactive_reason, mentions_blocked_topic, permitted_turns, proactive_pause_control, quiet_until, slower_until, topic_key
from ...personalization.retirement import SourceFilter

from ..database import StateConflict
from .. import chat_schema
from . import work_sync
from . import companion_access, companion_dreams, opportunities, work_dreams, work_identity, work_items, work_outputs, work_notices, work_proactivity
from .session_inputs import SessionInputs
from .usage_view import conversation_calls, conversation_usage, summarize
from .work_presentation import attach_choices, attach_confirmations, attach_lookups, attach_receipts
from .work_context import SCHEMA, WorkContext, classify


class StaleQuestion(StateConflict):
    def __init__(self):
        super().__init__('原问题已过期或会话已变化。请查看最新消息，直接说出你的要求。')


class ProactiveChatRecords(WorkContext):
    def __init__(self, store, *, clock=None, interval=None, notice_failure=None):
        self.notice_failure = notice_failure
        self.enqueue_desktop = None
        self.store = store
        self.clock = clock or (lambda: datetime.now().astimezone())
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
                CREATE TABLE IF NOT EXISTS proactive_topic_blocks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL UNIQUE, memory_id INTEGER,
                    expires_at TEXT, source_message INTEGER, created_at TEXT NOT NULL, revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS proactive_topic_blocks_memory
                    ON proactive_topic_blocks(memory_id, revoked_at, expires_at);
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
                CREATE TABLE IF NOT EXISTS main_session_permission_modes (
                    session_id INTEGER PRIMARY KEY REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL CHECK(mode IN ('ask','auto','full')),
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS proactive_chat_sessions (
                    session_id INTEGER PRIMARY KEY REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
                    parent_session_id INTEGER REFERENCES main_conversation_sessions(id) ON DELETE SET NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    handoff_summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    archived_at TEXT
                );
                CREATE TABLE IF NOT EXISTS main_conversation_web_reads (
                    message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                    generation INTEGER NOT NULL, created_at TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS main_handoff_replies (
                    draft_id INTEGER PRIMARY KEY REFERENCES main_conversation_handoff_records(id) ON DELETE CASCADE,
                    reply_id INTEGER NOT NULL UNIQUE REFERENCES main_conversation_messages(id) ON DELETE CASCADE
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
            # 该表属于主动聊天的新生命周期元数据；旧库的升级指纹可能已完成，
            # 因此必须在每次启动时显式幂等创建，不能只依赖历史 upgrade 脚本。
            db.execute('''CREATE TABLE IF NOT EXISTS proactive_chat_sessions (
                session_id INTEGER PRIMARY KEY REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
                parent_session_id INTEGER REFERENCES main_conversation_sessions(id) ON DELETE SET NULL,
                status TEXT NOT NULL DEFAULT 'active',
                handoff_summary TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                archived_at TEXT
            )''')
            if 'diagnostics' not in {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_memory_recall)')}:
                db.execute('ALTER TABLE main_conversation_memory_recall ADD COLUMN diagnostics TEXT')
            if 'changed_at' not in {row['name'] for row in db.execute('PRAGMA table_info(main_work_changes)')}:
                db.execute('ALTER TABLE main_work_changes ADD COLUMN changed_at TEXT')
            session_columns = {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_sessions)')}
            for name, definition in [('model_selection', 'TEXT'), ('custom_title', 'TEXT'),
                                     ('work_thread', 'INTEGER NOT NULL DEFAULT 0'),
                                     ('thinking_level', 'TEXT')]:
                if name not in session_columns:
                    db.execute(f'ALTER TABLE main_conversation_sessions ADD COLUMN {name} {definition}')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(proactive_chat_state)')}
            for obsolete in ('min_hours', 'max_hours'):
                if obsolete in columns:
                    db.execute(f'ALTER TABLE proactive_chat_state DROP COLUMN {obsolete}')
            for name, definition in {'daily_limit': 'INTEGER NOT NULL DEFAULT 3',
                                     'awake_start': "TEXT NOT NULL DEFAULT '08:00'",
                                     'awake_end': "TEXT NOT NULL DEFAULT '22:00'",
                                     'sleep_limit': 'INTEGER NOT NULL DEFAULT 0',
                                     'min_idle_minutes': 'INTEGER NOT NULL DEFAULT 45',
                                     'jitter_minutes': 'INTEGER NOT NULL DEFAULT 30',
                                     'max_unanswered': 'INTEGER NOT NULL DEFAULT 2',
                                     'sleep_sent_count': 'INTEGER NOT NULL DEFAULT 0',
                                     'pause_reason': "TEXT NOT NULL DEFAULT 'none'",
                                     'proactive_session_id': 'INTEGER', 'proactive_read_through': 'INTEGER NOT NULL DEFAULT 0',
                                     'companion_revision': 'INTEGER NOT NULL DEFAULT 0',
                                     'activity_at': 'TEXT', 'activity_revision': 'INTEGER NOT NULL DEFAULT 0',
                                     'hidden_through_message_id': 'INTEGER NOT NULL DEFAULT 0'}.items():
                if name not in columns:
                    db.execute(f'ALTER TABLE proactive_chat_state ADD COLUMN {name} {definition}')
            generation_columns = {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_generations)')}
            if 'activity_revision' not in generation_columns:
                db.execute('ALTER TABLE main_conversation_generations ADD COLUMN activity_revision INTEGER NOT NULL DEFAULT 0')
            if 'proactive_session_id' not in generation_columns:
                db.execute('ALTER TABLE main_conversation_generations ADD COLUMN proactive_session_id INTEGER')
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
            if 'main_session_id' not in generation_columns:
                # 旧回合只能从已提交的回复确认归属，错误或删除后的孤立记录不归入当前会话。
                db.execute('ALTER TABLE main_conversation_generations ADD COLUMN main_session_id INTEGER')
                db.execute("""UPDATE main_conversation_generations AS g SET main_session_id=(
                    SELECT m.session_id FROM main_conversation_messages m
                    JOIN main_conversation_sessions s ON s.id=m.session_id
                    WHERE m.id=g.message_id AND m.role='assistant' AND s.work_thread=0
                    AND s.id NOT IN (SELECT session_id FROM proactive_chat_sessions))
                    WHERE g.source='reply' AND g.proactive_session_id IS NULL""")
            db.execute('CREATE INDEX IF NOT EXISTS conversation_generation_owner ON main_conversation_generations(main_session_id,id)')
            # 只在升级时划定历史边界，避免以后新增的偏好让无关旧对话突然不可用。
            if not db.execute("SELECT 1 FROM settings WHERE key='legacy_recall_through'").fetchone():
                through = 0
                if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone()
                        and db.execute("SELECT 1 FROM memories WHERE scope IN ('global','channel:wechat') LIMIT 1").fetchone()):
                    through = db.execute('SELECT last_message_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
                db.execute("INSERT INTO settings VALUES ('legacy_recall_through',?)", (str(through),))
            if 'reference_names' not in {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_messages)')}:
                db.execute("ALTER TABLE main_conversation_messages ADD COLUMN reference_names TEXT NOT NULL DEFAULT '[]'")
            if 'image_count' not in {row['name'] for row in db.execute('PRAGMA table_info(main_conversation_messages)')}:
                db.execute('ALTER TABLE main_conversation_messages ADD COLUMN image_count INTEGER NOT NULL DEFAULT 0')
            db.execute('CREATE INDEX IF NOT EXISTS main_conversation_message_session ON main_conversation_messages(session_id,id)')
            db.execute('CREATE INDEX IF NOT EXISTS main_conversation_updated ON main_conversation_messages(session_id,created_at)')
            if 'enabled' in columns and db.execute('SELECT enabled FROM proactive_chat_state WHERE id=1').fetchone()[0]:
                self._proactive_session(db, create=True)
            proactive_id = db.execute('SELECT proactive_session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
            if proactive_id is not None:
                self._ensure_proactive_meta(db, proactive_id)
            # 修复旧库计数与开关不一致；无法区分的旧暂停按用户手动暂停保留。
            state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            reason = self._pause_reason(state, state['max_unanswered'])
            if reason != state['pause_reason'] or state['paused'] != (reason != 'none'):
                db.execute('UPDATE proactive_chat_state SET paused=?,pause_reason=? WHERE id=1',
                           (int(reason != 'none'), reason))

            # Dreaming 自身也有独立的幂等升级（包括运行时元数据表）。
            # 不能只在主 schema 版本变化时执行，否则已存在的旧验收库或生产库
            # 会在新版本代码查询新表时直接失败。
            work_dreams.upgrade(db)
            opportunities.install(db)
            if upgrade:
                opportunities.upgrade_decisions(db)
                if 'desktop_notice' not in {r[1] for r in db.execute('PRAGMA table_info(main_conversation_generations)')}:
                    db.execute("""ALTER TABLE main_conversation_generations ADD COLUMN desktop_notice TEXT
                        CHECK(desktop_notice IN ('unknown','unavailable','suppressed','submitted','failed','withdrawn'))""")
            companion_dreams.install(db)
            # 该表是独立的幂等业务迁移；不能只依赖旧 schema 指纹，
            # 否则复用的桌面验收库会缺表。
            db.execute("""CREATE TABLE IF NOT EXISTS proactive_topic_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL UNIQUE, memory_id INTEGER,
                expires_at TEXT, source_message INTEGER, created_at TEXT NOT NULL, revoked_at TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS proactive_topic_blocks_memory ON proactive_topic_blocks(memory_id, revoked_at, expires_at)")
            work_notices.install(db)
            work_proactivity.install(db)
            db.execute("""CREATE TABLE IF NOT EXISTS work_receipt_queue (
                receipt INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                queue_id INTEGER NOT NULL REFERENCES runtime_input_queue(id) ON DELETE CASCADE
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS work_notice_outcomes (
                receipt INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                outcome INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS work_dispatch_operations (
                receipt INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                request_id TEXT NOT NULL REFERENCES conversation_decisions(request_id),
                origin INTEGER NOT NULL REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, proposal TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'proposed', UNIQUE(request_id,position)
            )""")
            db.execute('CREATE INDEX IF NOT EXISTS work_dispatch_by_origin ON work_dispatch_operations(origin)')
            # 每个总会话为一次真正受理的新派发分配稳定序号。它独立于 task_id、消息 id 和批次 position，
            # 续办/重做沿用原任务序号，重启或剩余任务变化都不会重新编号。
            db.execute("""CREATE TABLE IF NOT EXISTS work_dispatch_sequences (
                owner INTEGER NOT NULL REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
                task INTEGER NOT NULL,
                dispatch_sequence INTEGER NOT NULL,
                origin INTEGER NOT NULL REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                first_receipt INTEGER NOT NULL REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY(owner, task),
                UNIQUE(owner, dispatch_sequence)
            )""")
            db.execute('CREATE INDEX IF NOT EXISTS work_dispatch_sequences_task ON work_dispatch_sequences(task)')
            # 序号上界独立于回执生命周期，即使最后一条被移除也不复用旧号。
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='work_dispatch_counters'").fetchone():
                db.execute("""CREATE TABLE work_dispatch_counters (
                    owner INTEGER PRIMARY KEY REFERENCES main_conversation_sessions(id) ON DELETE CASCADE,
                    last_sequence INTEGER NOT NULL)""")
                # 只在升级时回填，可核验的新任务按首张回执排序。无来源的旧工作不猜归属。
                db.execute("""WITH first AS (
                    SELECT u.session_id AS owner,l.task,min(o.receipt) AS receipt
                    FROM work_dispatch_operations o JOIN main_work_tasks l ON l.receipt=o.receipt
                    JOIN main_conversation_messages u ON u.id=o.origin AND u.role='user'
                    JOIN main_conversation_messages r ON r.id=o.receipt AND r.session_id=u.session_id
                    WHERE o.status='accepted' AND json_valid(o.proposal)
                      AND json_extract(o.proposal,'$.action') IN ('current','project','reference','fork')
                      AND NOT EXISTS (SELECT 1 FROM work_dispatch_sequences d WHERE d.owner=u.session_id)
                    GROUP BY u.session_id,l.task)
                    INSERT INTO work_dispatch_sequences(owner,task,dispatch_sequence,origin,first_receipt,created_at)
                    SELECT owner,task,row_number() OVER (PARTITION BY owner ORDER BY f.receipt),o.origin,f.receipt,r.created_at
                    FROM first f JOIN work_dispatch_operations o ON o.receipt=f.receipt
                    JOIN main_conversation_messages r ON r.id=f.receipt""")
                db.execute("""INSERT INTO work_dispatch_counters SELECT owner,max(dispatch_sequence)
                    FROM work_dispatch_sequences GROUP BY owner""")
            # 本机回执可能含文件名，只用于界面；模型历史、摘要和记忆不读取它。
            db.execute("""CREATE TABLE IF NOT EXISTS local_reply_receipts (
                message INTEGER PRIMARY KEY REFERENCES main_conversation_messages(id) ON DELETE CASCADE,
                wechat_input INTEGER UNIQUE, content TEXT NOT NULL)""")
            # 派生索引随对应摘要删除，不修改已有会话表的校验记录。
            db.execute("""CREATE TABLE IF NOT EXISTS work_practice_candidates (
                owner INTEGER, number INTEGER, version INTEGER, evidence TEXT NOT NULL,
                PRIMARY KEY(owner,number,version,evidence),
                FOREIGN KEY(owner,number,version) REFERENCES main_dream_versions(owner,number,version) ON DELETE CASCADE
            )""")

            work_identity.install(db)
            work_sync.install(db, conversation=True)
            chat_schema.finish_upgrade(db, upgrade)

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
                    AND goal=? AND context_refs=? AND status IN ('draft','confirmed') ORDER BY id DESC LIMIT 1""",
                    (source, goal, json.dumps(list(context_refs), ensure_ascii=False))).fetchone()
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
        query = """SELECT e.generation_id,e.tool,e.phase,e.status,e.detail,e.created_at
                   FROM main_conversation_tool_events e JOIN main_conversation_generations g ON g.id=e.generation_id
                   WHERE g.main_session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)"""
        args = []
        if generation_id is not None:
            query += ' AND e.generation_id=?'
            args.append(generation_id)
        query += ' ORDER BY e.id DESC LIMIT ?'
        args.append(max(1, min(int(limit), 500)))
        with self.store.session() as db:
            rows = db.execute(query, args).fetchall()
        return [dict(row) | {'detail': json.loads(row['detail'])} for row in rows]

    def get(self, *, main=False, session_id=None):
        with self.store.session() as db:
            db.execute('BEGIN')
            state = dict(db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone())
            now = self.clock()
            today = now.date().isoformat()
            if state['daily_date'] != today:
                # 先按原日期核对夜间额度，避免换日后把昨日次数归给今天。
                state.update(daily_date=today, generated_count=0, sent_count=0,
                             sleep_sent_count=self._sleep_count(state, now))
            if not main:
                owner = state['proactive_session_id']
                # 状态页可以在用户首次开启 Companion 前访问；此时还没有
                # 绑定会话，不能把 None 传给按会话存储的联网策略。
                state['network_mode'] = (companion_access.policy(db, owner)['mode']
                                         if owner is not None else 'autonomous')
                state['discovery_rounds'] = len(companion_access.usage(db, now)['rounds'])
                state['quiet_until'] = self._quiet_until(db, now)
                state['earliest_check_at'] = self._earliest_check(state, now)
            state['cost'] = {'status': 'unknown', 'amount': None}
            owner = (session_id or state['session_id']) if main else state['proactive_session_id']
            state['usage'] = summarize(conversation_calls(db, owner, main=main))
            column = 'main_session_id' if main else 'proactive_session_id'
            state['generations'] = [dict(row) for row in db.execute(
                f'SELECT * FROM main_conversation_generations WHERE {column}=? ORDER BY id DESC LIMIT 32', (owner,))]
            return state

    def session_usage(self, owner, *, main):
        with self.store.session() as db:
            db.execute('BEGIN')
            if main:
                self.require_main_session(owner, db=db, allow_archived=True)
            elif not db.execute('SELECT 1 FROM proactive_chat_sessions WHERE session_id=?', (owner,)).fetchone():
                raise KeyError(owner)
            return conversation_usage(db, owner, main=main, now=self.clock())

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
            awake = True
            begin = now.replace(hour=0, minute=0, second=0, microsecond=0)
            next_begin = finish = begin + timedelta(days=1)
        return awake, begin, finish, next_begin

    @staticmethod
    def _sleep_count(row, now):
        return row['sleep_sent_count'] if row['daily_date'] == now.date().isoformat() else 0

    @staticmethod
    def _evaluations(row, now):
        return row['generated_count'] if row['daily_date'] == now.date().isoformat() else 0

    def _due(self, db, now, row, *, reserving=False):
        # 日限按评估次数消耗，夜间限制按实际发送计；跳过也必须保留用户的降频要求。
        consumed = self._evaluations(row, now) + int(reserving)
        awake, _, finish, next_begin = self._window(row, now)
        limit = max(0, int(row['daily_limit']))
        if not awake:
            sleep_limit = max(0, int(row.get('sleep_limit', 0) if isinstance(row, dict) else row['sleep_limit']))
            sleep_sent = self._sleep_count(row, now)
            if sleep_sent >= sleep_limit:
                return next_begin.isoformat()
            # 夜间仅应用明确的降频要求，未读等弱信号不改变夜间分配。
            pace = opportunities.pace(db, row['proactive_session_id'], now, feedback=False)
            target = now + (next_begin - now) * pace / (sleep_limit - sleep_sent + 1)
            return min(target, next_begin).isoformat()
        if limit <= consumed:
            return next_begin.isoformat()
        pace = opportunities.pace(db, row['proactive_session_id'], now)
        slots = limit - consumed
        target = now + timedelta(seconds=max(1.0, (finish - now).total_seconds()) * pace / (slots + 1))
        jitter = int(row['jitter_minutes'] or 0)
        if jitter:
            target += timedelta(minutes=self.interval(-jitter, jitter))
        target = max(now + timedelta(minutes=15), target)
        return next_begin.isoformat() if target >= finish else target.isoformat()

    @staticmethod
    def _pause_reason(row, limit, paused=None):
        if paused is not None:
            return 'manual' if paused else 'none'
        if row['pause_reason'] == 'manual' or (row['paused'] and row['pause_reason'] == 'none'):
            return 'manual'
        # 零上限是配置禁止发送，不是用户没有回复。
        return 'unanswered' if 0 < limit <= row['unanswered_count'] else 'none'

    def configure(self, *, enabled=None, paused=None, daily_limit=None, awake_start=None, awake_end=None,
                  sleep_limit=None, min_idle_minutes=None, jitter_minutes=None, max_unanswered=None, network_mode=None):
        now = self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            # 联网权限是会话属性。用户可以先选权限、再开启主动聊天，
            # 因此必须先建立唯一的 Companion 会话，再写入策略。
            if network_mode is not None and row['proactive_session_id'] is None:
                self._proactive_session(db, create=True)
                row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if network_mode is not None:
                companion_access.configure(db, row['proactive_session_id'], network_mode)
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
            reason = self._pause_reason(row, values['max_unanswered'], paused)
            if paused is False:
                db.execute("DELETE FROM settings WHERE key IN ('companion_quiet_until','companion_slower_until')")
            stop = int(reason != 'none')
            if on:
                self._proactive_session(db, create=True)
            elif row['enabled']:
                opportunities.cancel_binding(db, self._proactive_session(db), now)
            candidate = dict(row)
            candidate.update(values)
            query = """UPDATE proactive_chat_state SET enabled=?,paused=?,pause_reason=?,daily_limit=?,awake_start=?,awake_end=?,
                sleep_limit=?,min_idle_minutes=?,jitter_minutes=?,max_unanswered=?,next_due_at=?,activity_at=?,
                unanswered_count=CASE WHEN ? THEN 0 ELSE unanswered_count END,
                companion_revision=companion_revision+1,updated_at=? WHERE id=1"""
            db.execute(query, (on, stop, reason, int(values['daily_limit']), values['awake_start'], values['awake_end'], int(values['sleep_limit']),
                int(values['min_idle_minutes']), int(values['jitter_minutes']), int(values['max_unanswered']),
                self._due(db, now, candidate), now.isoformat(), paused is False,
                now.isoformat()))
        return self.get()

    def set_companion_pause(self, db, paused, now):
        """在当前回复事务内应用会话级主动聊天控制。"""
        if type(paused) is not bool:
            raise StateConflict('主动聊天暂停状态无效')
        row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
        if not row or not row['proactive_session_id']:
            raise StateConflict('主动聊天会话不存在')
        if not paused:
            db.execute("DELETE FROM settings WHERE key IN ('companion_quiet_until','companion_slower_until')")
        reason = 'manual' if paused else 'none'
        db.execute("""UPDATE proactive_chat_state SET paused=?,pause_reason=?,unanswered_count=CASE WHEN ? THEN 0 ELSE unanswered_count END,
            next_due_at=?,companion_revision=companion_revision+1,updated_at=? WHERE id=1""",
                   (int(paused), reason, int(not paused),
                    self._due(db, now, row), now.isoformat()))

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

    def _resume_due(self, db, row, now):
        # 未来的复核不是错过的招呼。只保留当前绑定仍在等待的原时间，
        # 不从旧候选恢复被用户调整过的排期；到点仍走完整的资格和来源检查。
        slot = datetime.fromisoformat(row['next_due_at']) if row['next_due_at'] else None
        if (slot and slot.utcoffset() == now.utcoffset() and slot > now and db.execute("""
                SELECT 1 FROM proactive_opportunities WHERE scope='companion' AND binding=?
                AND status='deferred' AND next_check=? AND next_check<expires LIMIT 1""",
                (row['proactive_session_id'], slot.timestamp())).fetchone()):
            return row['next_due_at']
        return self._due(db, now, row)

    def restart(self, *, after_suspend=False):
        now = self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if not after_suspend:
                db.execute("UPDATE companion_reflection SET status='uncertain' WHERE status='running'")
                db.execute("UPDATE main_dream_queue SET status='uncertain' WHERE status='running'")
            interrupted = db.execute("""UPDATE main_conversation_generations SET status='interrupted',error=?
                WHERE status='generating' AND (NOT ? OR source='proactive') RETURNING id,source,started_at""",
                                     ('system_resumed' if after_suspend else 'service_stopped', after_suspend)).fetchall()
            for generation in interrupted:
                opportunities.finish(db, generation['id'], now, status='cancelled', reason='interrupted')
                self._release_unstarted(db, generation)
            status = row['generation_status'] if after_suspend and not interrupted else 'idle'
            db.execute('''UPDATE proactive_chat_state SET generation_status=?,next_due_at=?,
                activity_at=?,activity_revision=activity_revision+?,updated_at=? WHERE id=1''',
                       (status, self._resume_due(db, row, now), now.isoformat(),
                        int(not after_suspend), now.isoformat()))

    def invalidate_generation(self):
        with self.store.session() as db:
            db.execute('UPDATE proactive_chat_state SET companion_revision=companion_revision+1 WHERE id=1')

    def _record_activity(self, db, row, now, *, companion, replied):
        # 工作整理和自动开口分别核对各自的活动版本。总会话操作不能恢复陪伴暂停。
        stamp = now.isoformat()
        if not companion:
            db.execute("""UPDATE proactive_chat_state SET activity_at=?,activity_revision=activity_revision+1,
                          updated_at=? WHERE id=1""", (stamp, stamp))
            return
        db.execute("""UPDATE proactive_chat_state SET last_user_at=?,companion_revision=companion_revision+1,
            unanswered_count=CASE WHEN ? THEN 0 ELSE unanswered_count END,
            paused=CASE WHEN ? AND pause_reason='unanswered' THEN 0 ELSE paused END,
            pause_reason=CASE WHEN ? AND pause_reason='unanswered' THEN 'none' ELSE pause_reason END,
            next_due_at=?,updated_at=? WHERE id=1""",
            (stamp, replied, replied, replied, self._due(db, now, row), stamp))

    @classmethod
    def is_companion_control(cls, text, now):
        return bool(access_command(text) or lookup_turn(text) or asks_proactive_reason(text)
                    or cls._topic_control(text)[0] or proactive_pause_control(text)
                    or slower_until(text, now) or quiet_until(text, now))

    def user_activity(self, *, now=None, content=None, reference_names=(), proactive_session=False, image_count=0,
                      create_proactive_session=False, session_id=None, answer_to=None, defer_dream=False):
        now = now or self.clock()
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            replied = proactive_session and content is not None
            # 先核对目标和回答关系，再切换 draft 绑定；失败请求不能污染当前会话
            # 或使在途生成失效。校验目标必须使用请求指定的 session，而不是旧 current。
            if content is not None and answer_to is not None:
                owner = (session_id if proactive_session and session_id is not None
                         else self._proactive_session(db) if proactive_session else session_id or self._current(db))
                self._validate_question(db, owner, answer_to, local=not proactive_session and session_id is None)
            if replied and session_id is not None and session_id != self._proactive_session(db):
                self._activate_proactive_session(db, session_id, now=now.isoformat())
                row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if replied:
                owner = self._proactive_session(db)
                control = self.is_companion_control(content, now)
                opportunities.mark_reply(db, owner, content, now, control=control)
                if slower := slower_until(content, now):
                    db.execute("INSERT OR REPLACE INTO settings VALUES ('companion_slower_until',?)",
                               (str(slower.timestamp()),))
            self._record_activity(db, row, now, companion=proactive_session, replied=replied)
            if content is not None:
                if proactive_session and create_proactive_session:
                    self._proactive_session(db, create=True)
                message = self._append_message(db, 'user', 'user', content, now.isoformat(),
                                               proactive_session=proactive_session, image_count=image_count, reference_names=reference_names,
                                               session_id=session_id, defer_dream=defer_dream)
                if proactive_session and (until := quiet_until(content, now)):
                    db.execute("INSERT OR REPLACE INTO settings VALUES ('companion_quiet_until',?)", (until.isoformat(),))
                if proactive_session and row['enabled'] and not control:
                    opportunities.user_turn(db, self._proactive_session(db), message, content, now)
                if answer_to is not None and not proactive_session:
                    db.execute('INSERT INTO main_question_answers VALUES (?,?)', (message, answer_to))
                return message

    @staticmethod
    def _validate_question(db, owner, answer_to, *, local):
        last = db.execute('''SELECT id,source,content FROM main_conversation_messages
            WHERE session_id=? ORDER BY id DESC LIMIT 1''', (owner,)).fetchone()
        if (not last or last['id'] != answer_to or last['source'] not in ('reply', 'proactive')
                ):
            raise StaleQuestion()
        if local:
            work = db.execute('SELECT number FROM main_work_members WHERE message=?', (answer_to,)).fetchone()
            if (work[0] if work else 0) != work_items.focus(db, owner):
                raise StaleQuestion()

    @staticmethod
    def _wechat_pinned(db, session_id):
        return (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wechat_private_binding'").fetchone()
                and db.execute('SELECT 1 FROM wechat_private_binding WHERE active=1 AND main_session_id=?',
                               (session_id,)).fetchone())

    def active_session_id(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._active_session(db)

    def session_permission_mode(self, session_id, *, db=None):
        if not session_id:
            return None
        with (self.store.session() if db is None else nullcontext(db)) as connection:
            row = connection.execute('SELECT mode FROM main_session_permission_modes WHERE session_id=?',
                                     (int(session_id),)).fetchone()
            return row['mode'] if row else None

    def set_session_permission_mode(self, session_id, mode, *, db=None):
        if mode not in {'ask', 'auto', 'full'}:
            raise ValueError('未知的会话权限')
        with (self.store.session() if db is None else nullcontext(db)) as connection:
            self.require_main_session(session_id, db=connection, allow_archived=True)
            connection.execute("""INSERT INTO main_session_permission_modes(session_id,mode,updated_at)
                                  VALUES(?,?,datetime('now'))
                                  ON CONFLICT(session_id) DO UPDATE SET mode=excluded.mode,updated_at=excluded.updated_at""",
                               (int(session_id), mode))
            return mode

    def require_main_session(self, session_id, *, db=None, allow_work=False, allow_archived=False):
        with (self.store.session() if db is None else nullcontext(db)) as connection:
            if connection.execute('''SELECT 1 FROM main_conversation_sessions WHERE id=? AND (archived=0 OR ?)
                AND (work_thread=0 OR ?) AND id NOT IN (SELECT session_id FROM proactive_chat_sessions)''',
                                  (session_id, allow_archived, allow_work)).fetchone() is None:
                if allow_archived:
                    raise StateConflict('总会话不存在，请刷新列表')
                raise StateConflict('共享的总会话已归档或删除，请在电脑端重新共享')

    @staticmethod
    def _active_session(db):
        session_id = db.execute('SELECT session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
        if session_id is None:
            session_id = db.execute('INSERT INTO main_conversation_sessions DEFAULT VALUES RETURNING id').fetchone()[0]
            db.execute('UPDATE proactive_chat_state SET session_id=? WHERE id=1', (session_id,))
        return session_id

    @staticmethod
    def _ensure_proactive_meta(db, session_id, *, parent_session_id=None, summary='', status='active', created_at=None):
        if session_id is None:
            return
        existing = db.execute('SELECT 1 FROM proactive_chat_sessions WHERE session_id=?', (session_id,)).fetchone()
        if existing:
            return
        db.execute('''INSERT INTO proactive_chat_sessions(
            session_id,parent_session_id,status,handoff_summary,created_at)
            VALUES (?,?,?,?,?)''', (session_id, parent_session_id, status, summary, created_at or datetime.now().astimezone().isoformat()))

    @staticmethod
    def _proactive_session(db, *, create=False):
        session_id = db.execute('SELECT proactive_session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
        if session_id is None and create:
            session_id = db.execute('INSERT INTO main_conversation_sessions DEFAULT VALUES RETURNING id').fetchone()[0]
            db.execute('UPDATE proactive_chat_state SET proactive_session_id=? WHERE id=1', (session_id,))
            ProactiveChatRecords._ensure_proactive_meta(db, session_id)
        elif session_id is not None:
            ProactiveChatRecords._ensure_proactive_meta(db, session_id)
        return session_id

    @staticmethod
    def _proactive_has_user_message(db, session_id):
        return bool(db.execute('''SELECT 1 FROM main_conversation_messages
            WHERE session_id=? AND role='user' LIMIT 1''', (session_id,)).fetchone())

    @staticmethod
    def _activate_proactive_session(db, session_id, *, now):
        """Bind a draft only when its first user turn is actually being written."""
        current = ProactiveChatRecords._proactive_session(db)
        if current == session_id:
            return session_id
        row = db.execute('''SELECT p.status,p.parent_session_id,s.archived
            FROM proactive_chat_sessions p JOIN main_conversation_sessions s ON s.id=p.session_id
            WHERE p.session_id=?''', (session_id,)).fetchone()
        if row is None:
            raise KeyError(session_id)
        if row['status'] != 'draft' or row['archived'] or ProactiveChatRecords._proactive_has_user_message(db, session_id):
            raise StateConflict('主动聊天会话已切换，请在当前会话中继续。')
        if current is not None:
            opportunities.cancel_binding(db, current, datetime.fromisoformat(now))
            ProactiveChatRecords._ensure_proactive_meta(db, current)
            db.execute("""UPDATE proactive_chat_sessions SET status='superseded',archived_at=?
                WHERE session_id=?""", (now, current))
        db.execute("""UPDATE proactive_chat_sessions SET status='active',archived_at=NULL
            WHERE session_id=?""", (session_id,))
        db.execute('UPDATE main_conversation_sessions SET archived=0 WHERE id=?', (session_id,))
        db.execute('''UPDATE proactive_chat_state SET proactive_session_id=?,proactive_read_through=0,
            generation_status='idle',companion_revision=companion_revision+1,updated_at=? WHERE id=1''',
                   (session_id, now))
        return session_id

    def proactive_session(self):
        with self.store.session() as db:
            current = self._proactive_session(db)
            row = db.execute('''SELECT s.proactive_session_id AS id,
                EXISTS(SELECT 1 FROM main_conversation_messages m WHERE m.session_id=s.proactive_session_id
                    AND m.source='proactive' AND m.id>s.proactive_read_through) AS unread,
                p.parent_session_id, p.status, p.handoff_summary, p.created_at
                FROM proactive_chat_state s LEFT JOIN proactive_chat_sessions p
                  ON p.session_id=s.proactive_session_id WHERE s.id=1''').fetchone()
            # 旧缓存没有记忆依赖信息，不直接复用；只从可核对的上一段聊天重建。
            summary = self._proactive_handoff_summary(db, row['parent_session_id']) if row['parent_session_id'] else ''
            return dict(row) | {'unread': bool(row['unread']), 'current': current is not None, 'handoff_summary': summary}

    def work_threads(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute('''SELECT s.id, s.archived,
                coalesce(s.custom_title, (SELECT substr(content,1,60) FROM main_conversation_messages
                   WHERE session_id=s.id AND role='user' ORDER BY id LIMIT 1), '工作进展') AS title,
                (SELECT max(created_at) FROM main_conversation_messages WHERE session_id=s.id) AS updated_at
                FROM main_conversation_sessions s WHERE work_thread=1 ORDER BY s.id DESC''')]

    def create_work_thread(self, title=None):
        with self.store.session() as db:
            return db.execute('INSERT INTO main_conversation_sessions(work_thread,custom_title) VALUES (1,?) RETURNING id',
                              (title,)).fetchone()[0]

    def require_conversation(self, space, number, *, archived=False, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as conn:
            row = conn.execute('''SELECT s.archived,s.work_thread,p.status FROM main_conversation_sessions s
                LEFT JOIN proactive_chat_sessions p ON p.session_id=s.id WHERE s.id=?''', (number,)).fetchone()
            if not row or (row['archived'] and not archived):
                raise StateConflict('会话已归档或删除，请刷新列表')
            actual = 'proactive' if row['status'] else 'work' if row['work_thread'] else 'main'
            if actual != space or (space == 'main' and number != self._active_session(conn)):
                raise StateConflict('当前会话已变化，请刷新后再操作')

    def manage_main_session(self, number, action, title=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self.require_main_session(number, db=db, allow_archived=True)
            if action == 'rename':
                if not title or not str(title).strip():
                    raise StateConflict('会话名称不能为空')
                db.execute('UPDATE main_conversation_sessions SET custom_title=? WHERE id=?', (str(title).strip(), number))
                return
            if action == 'restore':
                db.execute('UPDATE main_conversation_sessions SET archived=0 WHERE id=?', (number,))
                return
            if number == self._active_session(db):
                raise StateConflict('当前总会话不能归档或删除，请先切换到其他会话')
            if self._wechat_pinned(db, number):
                raise StateConflict('微信仍绑定此会话，请先切换微信会话')
            if action == 'delete':
                self._delete_session(db, number)
            elif action == 'archive':
                db.execute('UPDATE main_conversation_sessions SET archived=1 WHERE id=?', (number,))
            else:
                raise ValueError(action)

    def manage_conversation(self, space, number, action, title=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self.require_conversation(space, number, archived=action == 'restore', db=db)
            if action == 'rename':
                db.execute('UPDATE main_conversation_sessions SET custom_title=? WHERE id=?', (title, number))
                return
            if space == 'main':
                raise StateConflict('请使用总会话管理入口')
            if space == 'work':
                if action == 'delete':
                    self._delete_session(db, number)
                elif action in ('archive', 'restore'):
                    db.execute('UPDATE main_conversation_sessions SET archived=? WHERE id=?',
                               (action == 'archive', number))
                else:
                    raise ValueError(action)
                return
            if action == 'archive' and number == self._proactive_session(db):
                raise StateConflict('这是当前主动聊天，请先新建聊天，再归档此会话。')
            if self._wechat_pinned(db, number):
                raise StateConflict('微信仍绑定此会话，请先切换微信会话')
            if action == 'delete':
                return self._delete_proactive_session_in_transaction(db, number)
            elif action in ('archive', 'restore'):
                db.execute('UPDATE main_conversation_sessions SET archived=? WHERE id=?', (action == 'archive', number))
            else:
                raise ValueError(action)

    def proactive_sessions(self):
        with self.store.session() as db:
            current = self._proactive_session(db)
            rows = db.execute('''SELECT p.session_id AS id,p.parent_session_id,p.status,p.handoff_summary,
                    p.created_at,p.archived_at,s.archived,
                    (p.session_id=? ) AS is_current,
                    (SELECT max(created_at) FROM main_conversation_messages WHERE session_id=p.session_id) AS updated_at,
                    coalesce(s.custom_title,(SELECT substr(content,1,80) FROM main_conversation_messages
                              WHERE session_id=p.session_id AND role='user' ORDER BY id LIMIT 1),'主动聊天') AS title
                FROM proactive_chat_sessions p JOIN main_conversation_sessions s ON s.id=p.session_id ORDER BY p.created_at DESC,p.session_id DESC''', (current,)).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def _proactive_handoff_summary(db, session_id):
        # 摘要不携带记忆授权。只纳入用户原话和可证明未使用记忆的助手回复。
        rows = db.execute('''SELECT m.id,m.role,m.source,m.content FROM (
                SELECT id,role,source,content FROM main_conversation_messages
                WHERE session_id=? ORDER BY id DESC LIMIT 12) m
            LEFT JOIN main_conversation_memory_recall r ON r.message=m.id
            WHERE EXISTS(SELECT 1 FROM proactive_chat_sessions WHERE session_id=? AND status IN ('active','superseded'))
              AND ((m.role='user' AND m.source='user') OR
                   (m.role='assistant' AND m.source IN ('reply','proactive') AND r.memory_ids='[]'
                    AND json_valid(r.diagnostics) AND json_extract(r.diagnostics,'$.history_memory_ids') IS NULL))
            ORDER BY m.id DESC''', (session_id, session_id)).fetchall()
        # 先按原始轮次排除一次性查询，不让接续摘要把查询或其回复重新带入自动选题。
        lookups = companion_access.lookup_messages(db, (row['id'] for row in rows if row['role'] == 'user'))
        rows = permitted_turns([dict(row) for row in reversed(rows)], set(), lookups=lookups)
        rows = SourceFilter.load(db).history(rows)
        if not rows:
            return ''
        lines = ['上一段主动聊天的接续资料：']
        for row in rows:
            content = ' '.join((row['content'] or '').split())
            if len(content) > 400:
                content = content[:397] + '...'
            lines.append(('用户：' if row['role'] == 'user' else '助手：') + content)
        summary = '\n'.join(lines)
        return summary[:5000]

    def create_proactive_session(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            parent = self._proactive_session(db, create=True)
            now = self.clock().isoformat()
            child = db.execute('INSERT INTO main_conversation_sessions DEFAULT VALUES RETURNING id').fetchone()[0]
            if parent:
                self._ensure_proactive_meta(db, parent)
            summary = self._proactive_handoff_summary(db, parent) if parent else ''
            self._ensure_proactive_meta(db, child, parent_session_id=parent, summary=summary,
                                       status='draft', created_at=now)
            # Creating a session is not an activation. The scheduler continues
            # to target the previously bound session until the first user turn.
            return self.proactive_session_row(db, child) | {'current': False, 'draft': True}

    @staticmethod
    def proactive_session_row(db, session_id):
        row = db.execute('''SELECT p.session_id AS id,p.parent_session_id,p.status,p.handoff_summary,p.created_at,p.archived_at,
                (SELECT max(created_at) FROM main_conversation_messages WHERE session_id=p.session_id) AS updated_at
            FROM proactive_chat_sessions p WHERE p.session_id=?''', (session_id,)).fetchone()
        if row is None:
            raise KeyError(session_id)
        summary = ProactiveChatRecords._proactive_handoff_summary(db, row['parent_session_id']) if row['parent_session_id'] else ''
        return dict(row, handoff_summary=summary)

    def proactive_history(self, session_id):
        return self.messages(session_id=session_id, proactive_session=True)

    def require_proactive_session(self, session_id, *, writable=False):
        with self.store.session() as db:
            row = db.execute('''SELECT p.status, s.proactive_session_id AS current_id,
                    s2.archived, EXISTS(SELECT 1 FROM main_conversation_messages m
                        WHERE m.session_id=p.session_id AND m.role='user') AS has_user_message
                FROM proactive_chat_sessions p JOIN proactive_chat_state s ON s.id=1
                JOIN main_conversation_sessions s2 ON s2.id=p.session_id
                WHERE p.session_id=?''', (session_id,)).fetchone()
            if row is None:
                raise KeyError(session_id)
            if writable and (row['current_id'] != session_id and
                             not (row['status'] == 'draft' and not row['has_user_message'] and not row['archived'])):
                raise StateConflict('主动聊天已切换到新的会话，请在当前会话中继续。')
            return dict(row)

    def proactive_session_row_current(self):
        with self.store.session() as db:
            session_id = self._proactive_session(db)
            return self.proactive_session_row(db, session_id) if session_id else None

    def proactive_read(self, session_id, through):
        with self.store.session() as db:
            if db.execute('''UPDATE proactive_chat_state SET proactive_read_through=max(proactive_read_through,?)
                WHERE id=1 AND proactive_session_id=? AND EXISTS (
                    SELECT 1 FROM main_conversation_messages WHERE id=? AND session_id=? AND source='proactive')''',
                          (through, session_id, through, session_id)).rowcount != 1:
                raise KeyError(through)
            db.execute("""UPDATE proactive_opportunities SET feedback='opened'
                WHERE binding=? AND scope='companion' AND status='sent' AND feedback IS NULL AND message<=?""",
                (session_id, through))

    @staticmethod
    def local_control_pair(db, origin, receipt, prompt, text):
        """原文和确认预览仅供界面回查，不成为新的工作证据或模型输入。"""
        db.executemany('INSERT INTO local_reply_receipts(message,content) VALUES (?,?)',
                       ((origin, prompt), (receipt, text)))
        db.execute("UPDATE main_conversation_messages SET content='' WHERE id IN (?,?)", (origin, receipt))
        db.execute('DELETE FROM main_work_members WHERE message IN (?,?)', (origin, receipt))
        db.execute('DELETE FROM main_work_index WHERE message IN (?,?)', (origin, receipt))

    def record_control_history(self, prompt, result, *, session_id=None, proactive_session=False, now=None, dispatch=None, db=None):
        """将控制回执写入原会话，不为主动消息建立工作索引。"""
        now = now or self.clock()
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            owner = session_id or (self._proactive_session(db) if proactive_session else self._active_session(db))
            if proactive_session and owner != self._proactive_session(db):
                raise StateConflict('主动消息会话已变化。')
            # 目标检查必须发生在状态写入之前，旧 session 的失败请求不能改变 revision。
            self._record_activity(db, row, now, companion=proactive_session, replied=proactive_session)
            destination = {'proactive_session': True} if proactive_session else {'session_id': owner}
            user_id = self._append_message(db, 'user', 'user', prompt, now.isoformat(), **destination)
            reply_id = self._append_message(db, 'assistant', 'reply', result, now.isoformat(), **destination)
            if dispatch is not None:
                self.require_main_session(owner, db=db)
                if proactive_session or owner != self._active_session(db):
                    raise StateConflict('请在原总会话提交修改。')
                self._register_dispatch(db, reply_id, user_id, dispatch['request_id'], 1, dispatch['proposal'])
            return {'user_message_id': user_id, 'reply_message_id': reply_id, 'session_id': owner}

    @staticmethod
    def _register_dispatch(db, receipt, origin, request_id, position, proposal):
        db.execute("""INSERT INTO work_dispatch_operations(receipt,request_id,origin,position,proposal)
            VALUES (?,?,?,?,?)""", (receipt, request_id, origin, position, json.dumps(proposal, ensure_ascii=False)))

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

    def _append_message(self, db, role, source, content, now, *, reference_names=(), proactive_session=False, image_count=0,
                        session_id=None, defer_dream=False):
        local_chat = session_id is None and not proactive_session
        if session_id is not None:
            if proactive_session:
                if db.execute('''SELECT 1 FROM proactive_chat_sessions p
                    JOIN main_conversation_sessions s ON s.id=p.session_id
                    WHERE p.session_id=? AND s.archived=0''', (session_id,)).fetchone() is None:
                    raise StateConflict('主动聊天会话已归档或删除，请刷新列表')
            else:
                self.require_main_session(session_id, db=db, allow_work=True)
        else:
            session_id = self._proactive_session(db) if proactive_session else self._active_session(db)
        if session_id is None:
            raise StateConflict('主动聊天会话不存在')
        message_id = db.execute('''UPDATE proactive_chat_state SET last_message_id=last_message_id+1
            WHERE id=1 RETURNING last_message_id''').fetchone()[0]
        db.execute('''INSERT INTO main_conversation_messages(id,role,source,content,created_at,session_id,image_count,reference_names)
            VALUES (?,?,?,?,?,?,?,?)''', (message_id, role, source, content, now, session_id, image_count, json.dumps(reference_names)))
        if not proactive_session and source != 'work_notice' and content.strip():
            db.execute('''INSERT INTO main_work_index SELECT ?,? FROM main_conversation_sessions s
                WHERE s.id=? AND s.work_thread=0 AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions WHERE owner=s.id)''',
                (message_id, classify(role, content), session_id))
        if local_chat and (number := work_items.focus(db, session_id)):
            db.execute('INSERT INTO main_work_members VALUES (?,?)', (message_id, number))
            if not defer_dream:
                work_dreams.touch(db, session_id, number)
        return message_id

    @staticmethod
    def _quiet_until(db, now):
        until = db.execute("SELECT value FROM settings WHERE key='companion_quiet_until'").fetchone()
        return until[0] if until and now < datetime.fromisoformat(until[0]) else None

    @classmethod
    def _quiet(cls, db, now):
        return cls._quiet_until(db, now) is not None

    @staticmethod
    def _check_after(row):
        """时间槽和空闲门槛均须满足；冷启动没有用户活动时只看时间槽。"""
        if not row['next_due_at']:
            return None
        slot = datetime.fromisoformat(row['next_due_at'])
        if not row['last_user_at']:
            return slot
        idle = datetime.fromisoformat(row['last_user_at']) + timedelta(minutes=row['min_idle_minutes'])
        return max(slot, idle)

    def _earliest_check(self, state, now):
        if (not state['enabled'] or state['paused'] or state['quiet_until']
                or state['unanswered_count'] >= state['max_unanswered']
                or state['generated_count'] >= state['daily_limit']):
            return None
        check = self._check_after(state)
        if check is None:
            return None
        local = max(now, check.astimezone(now.tzinfo))
        awake, _, _, begin = self._window(state, local)
        if not awake and self._sleep_count(state, local) >= state['sleep_limit']:
            return begin.isoformat()
        return local.isoformat()

    def _ready(self, row, now, count):
        awake, _, _, _ = self._window(row, now)
        sleep_allowed = (not awake and self._sleep_count(row, now) < row['sleep_limit'])
        check = self._check_after(row)
        return (row['enabled'] and not row['paused'] and row['unanswered_count'] < row['max_unanswered']
                and count < row['daily_limit'] and row['generation_status'] != 'generating' and (awake or sleep_allowed)
                and check is not None and check <= now)

    def ready(self, *, check_budget=False):
        now = self.clock()
        with self.store.session() as db:
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if self._quiet(db, now):
                return False
            if check_budget:
                shared = self.store.daily_budget(db)
                if shared['limit'] is None or shared['used'] >= shared['limit']:
                    return False
        count = self._evaluations(row, now)
        return self._ready(row, now, count)

    def reserve(self, *, now=None, has_runnable_work=False, source='proactive', proactive_session=False, session_id=None):
        now = now or self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            # 自动主动消息仍保持单实例；用户前台回复按会话独立运行，
            # 不能因为 Main 或 Companion 另一侧正在生成而被拒绝。
            if row['generation_status'] == 'generating' and source != 'reply':
                return None
            count = self._evaluations(row, now)
            sent = row['sent_count'] if row['daily_date'] == now.date().isoformat() else 0
            if source == 'proactive':
                awake, _, _, _ = self._window(row, now)
                sleep_allowed = (not awake and self._sleep_count(row, now) < row['sleep_limit'])
                due_at = datetime.fromisoformat(row['next_due_at']) if row['next_due_at'] else None
                # 服务停机或睡眠期间错过的计划不补发；恢复后只建立今天的一个新候选时间。
                awake_start = self._parse_clock(row['awake_start'])
                woke_without_a_slot = (due_at is not None and due_at.time().replace(second=0, microsecond=0) == awake_start
                                       and due_at <= now and row['last_user_at']
                                       and datetime.fromisoformat(row['last_user_at']).date() < now.date())
                if (not awake and not sleep_allowed) or due_at is None or due_at.date() != now.date() or woke_without_a_slot:
                    next_due = self._due(db, now, row)
                    db.execute('UPDATE proactive_chat_state SET next_due_at=?,updated_at=? WHERE id=1',
                               (next_due, now.isoformat()))
                    return None
                if self._quiet(db, now) or not self._ready(row, now, count):
                    return None
            if has_runnable_work:
                # Worker/工作流忙时只拒绝本轮占用，不把未发送的主动额度当作
                # 已消费，也不把 next_due_at 推到下一个发送槽。Worker 结束后
                # scheduler 的 wake 会重新评估当前机会，避免后台工作把 Companion
                # 静默推迟数小时或在长任务期间无限重排。
                return None
            companion = proactive_session or source == 'proactive'
            target_session = main_session = None
            if companion:
                target_session = self._proactive_session(db)
                if session_id is not None or target_session is None:
                    raise StateConflict('主动聊天已变化，请刷新后重试')
            else:
                main_session = session_id or row['session_id']
                self.require_main_session(main_session, db=db)
            opportunity = None
            if source == 'proactive':
                opportunity = opportunities.select(db, target_session, now,
                    self.active_proactive_topic_blocks(db)['topics'], row['next_due_at'])
                if opportunity is None:
                    db.execute('UPDATE proactive_chat_state SET next_due_at=? WHERE id=1',
                               (self._due(db, now, row),))
                    return None
            generation = db.execute('''INSERT INTO main_conversation_generations(
                source,status,activity_at,started_at,activity_revision,proactive_session_id,main_session_id,opportunity_id)
                VALUES (?,'generating',?,?,?,?,?,?) RETURNING id''',
                (source, row['last_user_at' if companion else 'activity_at'], now.isoformat(),
                 row['companion_revision' if companion else 'activity_revision'], target_session, main_session, opportunity)).fetchone()[0]
            if source == 'proactive':
                opportunities.claim(db, opportunity, generation, now)
                db.execute('''UPDATE proactive_chat_state SET generation_status='generating',daily_date=?,
                    generated_count=?,sent_count=?,sleep_sent_count=?,last_generated_at=?,next_due_at=?,updated_at=? WHERE id=1''',
                           (now.date().isoformat(), count + 1, sent, self._sleep_count(row, now), now.isoformat(),
                            self._due(db, now, row, reserving=True), now.isoformat()))
            return generation

    def _claimed(self, db, generation, now):
        state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
        if not (state['enabled'] and not state['paused'] and db.execute("""
            SELECT 1 FROM main_conversation_generations WHERE id=? AND source='proactive'
            AND status='generating' AND activity_revision=? AND proactive_session_id=?""",
            (generation, state['companion_revision'], state['proactive_session_id'])).fetchone()):
            raise StateConflict('主动聊天已变化')
        item = opportunities.current(db, generation, state['proactive_session_id'], now,
                                     self.active_proactive_topic_blocks(db)['topics'])
        return state, item

    def claimed_opportunity(self, generation):
        with self.store.session() as db:
            db.execute('BEGIN')
            now = self.clock()
            state, claimed = self._claimed(db, generation, now)
            item = dict(claimed, in_chat_window=self._window(state, now)[0])
            if item['source_message']:
                item['anchor'] = dict(db.execute('''SELECT content,created_at FROM main_conversation_messages
                    WHERE id=? AND session_id=?''', (item['source_message'], item['binding'])).fetchone())
            return item

    def cooling_down(self, generation, decision):
        if not decision.topic or not decision.intent:
            return False
        key = opportunities.signature(f'{decision.intent}:{topic_key(decision.topic)}')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            now = self.clock()
            _, item = self._claimed(db, generation, now)
            if opportunities.recently_sent(db, item['binding'], key, now):
                return True
            db.execute('UPDATE proactive_opportunities SET cooldown_key=? WHERE id=?', (key, item['id']))
            return False

    def settle_silently(self, generation, decision, check_memory):
        now = self.clock()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            state, item = self._claimed(db, generation, now)
            if decision.candidate != item['id'] or decision.action == 'SEND':
                raise StateConflict('主动决策与本轮机会不匹配')
            check_memory(db)
            status, review = 'skipped', None
            next_due = state['next_due_at']
            if decision.action == 'DEFER':
                target = now + timedelta(minutes=decision.minutes)
                if target.timestamp() < item['expires']:
                    status, review = 'deferred', target
                    if state['generated_count'] < state['daily_limit']:
                        next_due = target.isoformat()
                else:
                    status = 'expired'
            opportunities.finish(db, generation, now, status=status, reason=decision.reason, review=review)
            db.execute("UPDATE main_conversation_generations SET status=? WHERE id=?", (status, generation))
            db.execute("""UPDATE proactive_chat_state SET generation_status='idle',next_due_at=?,updated_at=?
                WHERE id=1""", (next_due, now.isoformat()))

    def validate(self, generation, *, has_runnable_work=False):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM main_conversation_generations WHERE id=?', (generation,)).fetchone()
            state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if row is None or row['status'] != 'generating':
                raise StateConflict('聊天生成已终止')
            if ((row['source'] != 'reply' and state['companion_revision'] != row['activity_revision'])
                    or (row['proactive_session_id'] is not None and row['proactive_session_id'] != state['proactive_session_id'])
                    or has_runnable_work
                    or row['source'] == 'proactive' and (not state['enabled'] or state['paused'])):
                raise StateConflict('聊天触发条件已变化')

    @staticmethod
    def _topic_control(text):
        original = (text or '').strip()
        text = original.rstrip('。！？!?')
        if re.fullmatch(r'(?:以后|今后|从现在开始)?(?:别|不要|不再|禁止)(?:再)?主动(?:聊|提起|谈)(?:这个|这个话题|这件事)', text):
            return 'block', None
        # 用户常在同一句补充“我主动问时仍然可以聊”。主题只取控制动词
        # 后的第一个分句，不能把后续例外条件一起写进禁聊主题。
        topic_clause = r'(.{1,80}?)(?:[，,；;].*)?$'
        match = re.fullmatch(r'(?:以后|今后|从现在开始)?(?:别|不要|不再|禁止)(?:再)?主动(?:聊|提起|谈)(?:关于|有关)?' + topic_clause, text)
        if match:
            topic = re.sub(r'(?:这个)?(?:话题|主题)$', '', match[1].removesuffix('了')).strip(' ，,；;：:')
            return ('block', topic) if topic else (None, None)
        if (text.endswith(('吗', '么', '呢')) or '?' in original or '？' in original):
            return None, None
        match = re.fullmatch(r'(?:以后|今后|从现在开始)?(?:可以|能|请继续)主动(?:聊|提起|谈)(?:关于|有关)?' + topic_clause, text)
        if match:
            topic = re.sub(r'(?:这个)?(?:话题|主题)$', '', match[1].removesuffix('了')).strip(' ，,；;：:')
            return ('unblock', topic) if topic else (None, None)
        return None, None

    def proactive_topic_control(self, text, *, source_message=None):
        """持久化主动聊天禁聊主题；用户主动询问不触发解除。"""
        action, topic = self._topic_control(text)
        if not action:
            return None
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            owner = self._proactive_session(db)
            ids = set()
            if topic is None:
                if owner:
                    row = db.execute("""SELECT r.memory_ids,r.diagnostics FROM main_conversation_messages m
                        JOIN main_conversation_memory_recall r ON r.message=m.id
                        WHERE m.session_id=? AND m.source='proactive' ORDER BY m.id DESC LIMIT 1""", (owner,)).fetchone()
                    if row:
                        reasons = json.loads(row['diagnostics'] or '{}').get('sent_reasons', [])
                        ids = {int(number) for number, reason in zip(json.loads(row['memory_ids'] or '[]'), reasons)
                               if reason == 'interest'}
                topic = '上一条主动聊天中的兴趣'
            # 显式话题直接按文本持久化；不为寻找匹配 ID 扫描未授权的全局记忆。
            db.execute('UPDATE proactive_chat_state SET companion_revision=companion_revision+1 WHERE id=1')
            if action == 'block':
                for memory_id in ids or {None}:
                    db.execute("""INSERT INTO proactive_topic_blocks(topic,memory_id,source_message,created_at,revoked_at)
                        VALUES (?,?,?,?,NULL) ON CONFLICT(topic) DO UPDATE SET memory_id=excluded.memory_id,
                        source_message=excluded.source_message,created_at=excluded.created_at,revoked_at=NULL""",
                               (topic if memory_id is None else f'{topic}#{memory_id}', memory_id,
                                source_message, self.clock().isoformat()))
                return {'action': action, 'topic': topic, 'memory_ids': sorted(ids)}
            rows = db.execute("""SELECT id,topic,memory_id FROM proactive_topic_blocks
                WHERE revoked_at IS NULL AND (topic=? OR topic=?||'#'||memory_id)""", (topic, topic)).fetchall()
            # 兼容旧版本把“摄影，我主动问时仍然可以聊”整句写成主题的记录。
            # 只清理由已知控制例外短语构成的旧别名，不把用户真正定义的逗号主题误删。
            legacy = re.compile(r'(?:我主动问|除非我先问|主动问时|仍然可以聊)')
            if topic:
                legacy_rows = db.execute("""SELECT id,topic,memory_id FROM proactive_topic_blocks
                    WHERE revoked_at IS NULL AND memory_id IS NULL
                      AND (instr(topic,?)=1 OR instr(topic,?)=1)""", (topic + ',', topic + '，')).fetchall()
                rows += [row for row in legacy_rows
                         if legacy.search(row['topic'][len(topic) + 1:])]
            if rows:
                db.executemany("UPDATE proactive_topic_blocks SET revoked_at=? WHERE id=?",
                               ((self.clock().isoformat(), row['id']) for row in {row['id']: row for row in rows}.values()))
            return {'action': action, 'topic': topic, 'memory_ids': sorted(ids), 'revoked': len(rows)}

    def active_proactive_topic_blocks(self, db=None):
        now = self.clock().isoformat()
        with (self.store.session() if db is None else nullcontext(db)) as db:
            rows = db.execute("""SELECT topic,memory_id FROM proactive_topic_blocks
                WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)""", (now,)).fetchall()
            return {'memory_ids': {row['memory_id'] for row in rows if row['memory_id'] is not None},
                    'topics': {row['topic'].removesuffix(f"#{row['memory_id']}") if row['memory_id'] is not None
                               else row['topic'] for row in rows}}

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

    def unanswered_proactive_interests(self, *, window=2):
        """返回最近连续未回复的主动兴趣，作为降频冷却而非厌恶判断。

        只看同一主动会话中两条主动消息之间是否出现用户消息；用户回复
        会自然解除该兴趣的冷却，未回复不会写入负面偏好。
        """
        with self.store.session() as db:
            owner = self._proactive_session(db)
            if not owner or work_dreams.excluded(db, owner):
                return set()
            rows = db.execute("""SELECT m.id,r.memory_ids,r.diagnostics
                FROM main_conversation_messages m
                JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE m.session_id=? AND m.source='proactive'
                ORDER BY m.id DESC LIMIT ?""", (owner, max(1, int(window)))).fetchall()
            suppressed = set()
            for row in rows:
                next_proactive = db.execute("""SELECT min(id) FROM main_conversation_messages
                    WHERE session_id=? AND source='proactive' AND id>?""", (owner, row['id'])).fetchone()[0]
                answered = db.execute("""SELECT 1 FROM main_conversation_messages
                    WHERE session_id=? AND role='user' AND id>? AND id<? LIMIT 1""",
                    (owner, row['id'], next_proactive or 2**63-1)).fetchone()
                if answered:
                    break
                reasons = json.loads(row['diagnostics'] or '{}').get('sent_reasons', [])
                suppressed.update(number for number, reason in zip(json.loads(row['memory_ids'] or '[]'), reasons)
                                 if reason == 'interest')
            return suppressed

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

    def history_work_sources(self, messages):
        """按存储的绑定追踪回执和转述，不从回复正文猜测任务编号。"""
        if not messages:
            return {}
        with self.store.session() as db:
            rows = db.execute("""WITH first_work AS (SELECT u.session_id,min(u.id) AS start
                FROM main_work_tasks a JOIN main_conversation_messages u ON a.receipt=u.id GROUP BY u.session_id)
                SELECT m.id,m.source,l.task,r.diagnostics,m.id>f.start AS after_work,o.receipt AS dispatch
                FROM main_conversation_messages m LEFT JOIN main_work_tasks l ON l.receipt=m.id
                LEFT JOIN first_work f ON f.session_id=m.session_id
                LEFT JOIN work_dispatch_operations o ON o.receipt=m.id
                LEFT JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE m.role='assistant' AND m.id IN (SELECT value FROM json_each(?))""",
                (json.dumps(sorted(messages)),))
            sources = {}
            for row in rows:
                if row['task'] is not None:
                    sources[row['id']] = {row['task']}
                    continue
                tracked = json.loads(row['diagnostics'] or '{}').get('history_work_ids')
                if row['dispatch'] is not None:
                    # 未绑定的多项派发回执会被独立更新，不能沿用首项的模型来源。
                    sources[row['id']] = None
                elif tracked is not None:
                    sources[row['id']] = set(tracked)
                elif row['source'] == 'work_receipt' or row['after_work']:
                    # 旧库未记录转述关系，无法证明其中没有已经撤回的成果。
                    sources[row['id']] = None
            return sources

    def shared_history_tasks(self, generation, owner):
        with self.store.session() as db:
            return {r[0] for r in db.execute("""SELECT s.task_id FROM wechat_private_sessions s
                JOIN wechat_private_binding b ON b.generation=s.generation AND b.active=1
                JOIN runtime_tasks t ON t.id=s.task_id AND t.session_archived=0 AND t.session_deleted_at IS NULL
                WHERE b.generation=? AND b.main_session_id=?""", (generation, owner))}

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

    def last_recall(self, *, before=None):
        with self.store.session() as db:
            row = db.execute("""SELECT r.* FROM main_conversation_messages m
                LEFT JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE m.session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)
                AND m.role='assistant' AND (? IS NULL OR m.id<?) ORDER BY m.id DESC LIMIT 1""", (before, before)).fetchone()
            if row and row['message'] is not None:
                diagnostics = json.loads(row['diagnostics'] or '{}')
                if diagnostics.get('channel') == 'wechat':
                    return None
                diagnostics.pop('history_work_ids', None)
                if inherited := diagnostics.pop('history_memory_ids', []):
                    diagnostics['history_count'] = len(inherited)
                return dict(row) | {'memory_ids': json.loads(row['memory_ids']), 'diagnostics': diagnostics}

    def memory_usage_explanation(self, memory_id: int, *, limit=20):
        """返回不含记忆正文的召回解释，供管理界面说明使用/过滤原因。"""
        with self.store.session() as db:
            rows = db.execute("""SELECT m.id,m.created_at,m.source,
                    EXISTS(SELECT 1 FROM proactive_chat_sessions p WHERE p.session_id=m.session_id) AS companion,
                    r.memory_ids,r.available,r.selected,r.estimated_tokens,r.diagnostics
                FROM main_conversation_messages m JOIN main_conversation_memory_recall r ON r.message=m.id
                WHERE m.role='assistant' ORDER BY m.id DESC LIMIT ?""", (max(1, min(limit, 100)),)).fetchall()
        uses, omissions = [], []
        for row in rows:
            diagnostics = json.loads(row['diagnostics'] or '{}')
            ordered_ids = json.loads(row['memory_ids'] or '[]')
            ids = set(ordered_ids)
            if memory_id in ids:
                sent_reasons = diagnostics.get('sent_reasons') or []
                position = ordered_ids.index(memory_id)
                uses.append({'message_id': row['id'], 'created_at': row['created_at'],
                             'agent': 'companion' if row['companion'] or row['source'] == 'proactive' else 'main',
                             'scene': '主动聊天' if row['companion'] or row['source'] == 'proactive' else '总会话',
                             'reason': sent_reasons[position] if 0 <= position < len(sent_reasons) else '已进入本轮记忆上下文',
                             'estimated_tokens': row['estimated_tokens']})
                continue
            eligible = set(diagnostics.get('eligible_ids') or [])
            if memory_id in eligible:
                exclusions = diagnostics.get('exclusions') or {}
                reason = '本轮相关但受预算或上下文空间限制'
                if diagnostics.get('context_trimmed'):
                    reason = '已选中，但因上下文空间不足裁剪'
                elif exclusions.get('budget_tokens'):
                    reason = '超过本轮记忆 Token 预算'
                elif exclusions.get('budget_bytes'):
                    reason = '超过本轮记忆字节安全上限'
                omissions.append({'message_id': row['id'], 'created_at': row['created_at'], 'reason': reason})
        return {'last_usage': uses[0] if uses else None, 'recent_uses': uses[:5],
                'recent_omissions': omissions[:5],
                'not_used_reason': (omissions[0]['reason'] if omissions else
                                    '没有在最近的相关候选中命中' if not uses else None)}

    def complete(self, generation, text, *, check_memory=None, recall=None, proactive_session=False, session_id=None, draft_base=None, work_request=None, new_draft=False, direct_work=False, discussion=None, on_reply=None, companion_control=None, lookup=None, explain_before=None):
        completed_at = self.clock()
        now = completed_at.isoformat()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM main_conversation_generations WHERE id=?', (generation,)).fetchone()
            state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
            if (row is None or row['status'] != 'generating'
                    or (row['source'] != 'reply' and state['companion_revision'] != row['activity_revision'])
                    or (row['proactive_session_id'] is not None and row['proactive_session_id'] != state['proactive_session_id'])
                    or row['source'] == 'proactive' and (not state['enabled'] or state['paused'])):
                raise StateConflict('聊天生成已过期，不发送原定消息')
            companion = proactive_session or row['source'] == 'proactive'
            if companion:
                if (session_id is not None or row['proactive_session_id'] is None or work_request is not None
                        or draft_base or new_draft or direct_work):
                    raise StateConflict('主动聊天回复与原会话不匹配')
            elif not row['main_session_id'] or row['main_session_id'] != (session_id or state['session_id']):
                raise StateConflict('总会话回复与原会话不匹配')
            if row['source'] == 'proactive':
                awake, *_ = self._window(state, completed_at)
                if (self._quiet(db, completed_at) or state['daily_date'] != completed_at.date().isoformat()
                        or state['sent_count'] >= state['daily_limit']
                        or not awake and state['sleep_sent_count'] >= state['sleep_limit']):
                    raise StateConflict('主动聊天发送窗口已变化')
                topics = self.active_proactive_topic_blocks(db)['topics']
                opportunities.current(db, generation, row['proactive_session_id'], completed_at, topics)
                if mentions_blocked_topic(text, topics):
                    raise StateConflict('主动聊天内容命中禁聊限制')
            if check_memory is not None:
                check_memory(db)
            if work_request is not None:
                # 工作请求已由入口层直接提交 Runtime，不生成用户交接草稿。
                text = '正在创建工作任务…'
            source = row['source']
            if explain_before is not None:
                owner = row['proactive_session_id']
                if not companion or source != 'reply' or not db.execute("""SELECT 1 FROM main_conversation_messages
                        WHERE id=? AND session_id=? AND role='user'""", (explain_before, owner)).fetchone():
                    raise StateConflict('无法核对当前主动聊天记录')
                text = opportunities.explain_last_send(db, owner, explain_before,
                                                      self.active_proactive_topic_blocks(db)['topics'])
            message_id = self._append_message(db, 'assistant', source, text, now,
                                              proactive_session=proactive_session or source == 'proactive',
                                              session_id=row['main_session_id'] if on_reply else session_id)
            if lookup is not None:
                origin, detail = lookup
                # 前台联网可在发出查询时先占位。回执与回复同事务完成，不能覆盖另一轮的记录。
                db.execute("""INSERT INTO main_conversation_web_reads(message,generation,created_at,detail)
                    SELECT id,?,?,? FROM main_conversation_messages WHERE id=? AND session_id=? AND role='user'
                    ON CONFLICT(message) DO UPDATE SET detail=excluded.detail
                    WHERE main_conversation_web_reads.generation=excluded.generation""",
                    (generation, now, json.dumps(detail, ensure_ascii=False), origin,
                     row['proactive_session_id'] if companion else row['main_session_id']))
            if companion_control is not None:
                if not companion or source != 'reply':
                    raise StateConflict('只能在陪伴会话中调整陪伴设置')
                companion_control(db, row['proactive_session_id'], completed_at)
            if on_reply is not None:
                if companion or session_id is not None or work_request or new_draft or draft_base:
                    raise StateConflict('请在本机总会话单独提交控制请求。')
                on_reply(db, row['main_session_id'], message_id)
            if discussion:
                if companion or session_id is not None or work_request or new_draft or draft_base:
                    raise StateConflict('只能关联本机总会话的讨论。')
                work_identity.bind(db, row['main_session_id'], reply=message_id, **discussion)
            if work_request and work_request.get('request_id'):
                origin = work_request['origin']
                if not db.execute("""SELECT 1 FROM main_conversation_messages u
                        JOIN main_conversation_messages r ON r.session_id=u.session_id
                        WHERE u.id=? AND u.role='user' AND r.id=? AND u.content=?""",
                        (origin, message_id, work_request['prompt'])).fetchone():
                    raise StateConflict('原消息或会话已变化，未派发。')
                for position, proposal in enumerate(work_request['operations'], 1):
                    receipt = message_id if position == 1 else self._append_message(
                        db, 'assistant', source, text, now, session_id=session_id)
                    self._register_dispatch(db, receipt, origin, work_request['request_id'], position, proposal)
            if recall is not None:
                db.execute('''INSERT INTO main_conversation_memory_recall(message,available,selected,memory_ids,estimated_tokens,diagnostics)
                    VALUES (?,?,?,?,?,?)''', (message_id, recall['available'], recall['selected'],
                                           json.dumps(recall['memory_ids']), recall['estimated_tokens'],
                                           json.dumps(recall.get('diagnostics', {}))))
                # 与空闲重建共用同一准入条件；召回依赖在消息写入后才落库。
                db.execute(f"""DELETE FROM main_work_index WHERE message IN (
                    SELECT m.id FROM main_conversation_messages m WHERE m.id=?
                    AND NOT {work_dreams.WORK_EVIDENCE})""", (message_id,))
            if source == 'reply' and not proactive_session and work_request is None:
                owner = session_id or self._current(db)
                if draft_base:
                    versions = work_outputs.drafts(db, owner)
                    base = next((v for v in versions if v['id'] == draft_base), None)
                    if not base:
                        raise StateConflict('原稿已经移除或工作已切换，请重新选择。')
                    latest = max(v['version'] for v in versions if v['root'] == base['root'])
                    db.execute('INSERT INTO main_work_drafts VALUES (?,?,?,?)', (message_id, base['root'], draft_base, latest + 1))
                elif new_draft:
                    db.execute('INSERT INTO main_work_drafts VALUES (?,?,NULL,1)', (message_id, message_id))
            # 提交正文时还不知道系统通知结果。中途退出保留未知，不重播；旧记录和前台对话留空。
            db.execute("""UPDATE main_conversation_generations SET status='completed',message_id=?,
                desktop_notice=CASE WHEN source='proactive' THEN 'unknown' END WHERE id=?""", (message_id, generation))
            proactive = row['source'] == 'proactive'
            same_day = state['daily_date'] == completed_at.date().isoformat()
            generated = state['generated_count'] if same_day else 0
            sent = state['sent_count'] if same_day else 0
            sleep_sent = state['sleep_sent_count'] if same_day else 0
            sleep_sent += int(proactive and not self._window(state, completed_at)[0])
            if proactive:
                if self.enqueue_desktop is not None:
                    self.enqueue_desktop(db, generation, message_id, row['proactive_session_id'], completed_at)
                reason = (recall or {}).get('diagnostics', {}).get('proactive_reason', 'send')
                opportunities.finish(db, generation, completed_at, status='sent', reason=reason, message=message_id)
                next_due = self._due(db, completed_at, dict(state, sleep_sent_count=sleep_sent))
                db.execute('''UPDATE proactive_chat_state SET generation_status='idle',daily_date=?,generated_count=?,sent_count=?,sleep_sent_count=?,
                    next_due_at=?, unanswered_count=unanswered_count+?,
                    paused=CASE WHEN unanswered_count+?>=max_unanswered THEN 1 ELSE paused END,
                    pause_reason=CASE WHEN unanswered_count+?>=max_unanswered THEN 'unanswered' ELSE pause_reason END,
                    updated_at=? WHERE id=1''', (completed_at.date().isoformat(), generated, sent + 1,
                                               sleep_sent, next_due, 1, 1, 1, now))
            return message_id

    def record_desktop_notice(self, generation, message, outcome):
        with self.store.session() as db:
            db.execute("""UPDATE main_conversation_generations SET desktop_notice=?
                WHERE id=? AND message_id=? AND source='proactive' AND status='completed' AND desktop_notice='unknown'""",
                       (outcome, generation, message))

    def fail(self, generation, reason, *, release_unstarted=False, db=None):
        status = 'interrupted' if reason == 'interrupted' else 'failed'
        with (self.store.session() if db is None else nullcontext(db)) as connection:
            if db is None:
                connection.execute('BEGIN IMMEDIATE')
            row = connection.execute("""UPDATE main_conversation_generations SET status=?,error=?
                WHERE id=? AND status='generating' RETURNING id,source,started_at""", (status, reason, generation)).fetchone()
            if row is not None:
                if row['source'] == 'proactive':
                    opportunities.finish(connection, generation, self.clock(), status='cancelled', reason=status)
                    connection.execute("""UPDATE proactive_chat_state SET generation_status='idle' WHERE id=1
                        AND NOT EXISTS (SELECT 1 FROM main_conversation_generations
                                        WHERE source='proactive' AND status='generating')""")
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

    def reply_generation_id(self, message_id):
        with self.store.session() as db:
            row = db.execute("SELECT id FROM main_conversation_generations WHERE message_id=? AND source='reply'",
                             (message_id,)).fetchone()
            return row['id'] if row else None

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

    def session_thinking(self, number):
        with self.store.session() as db:
            row = db.execute('SELECT thinking_level FROM main_conversation_sessions WHERE id=?', (number,)).fetchone()
            return row[0] if row else None

    def bind_conversation_model(self, space, number, selection, level):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self.require_conversation(space, number, db=db)
            self._set_session_model(db, number, selection)
            db.execute('UPDATE main_conversation_sessions SET thinking_level=? WHERE id=?', (level, number))
            if space == 'proactive':
                db.execute('UPDATE proactive_chat_state SET companion_revision=companion_revision+1 WHERE id=1')

    def set_session_model(self, selection):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self._set_session_model(db, self._active_session(db), selection)
            db.execute('UPDATE proactive_chat_state SET activity_revision=activity_revision+1 WHERE id=1')

    @staticmethod
    def _set_session_model(db, session_id, selection):
        encoded = json.dumps(selection)
        db.execute('''UPDATE main_conversation_sessions SET model_selection=?,
            thinking_level=CASE WHEN model_selection=? THEN thinking_level END WHERE id=?''',
                   (encoded, encoded, session_id))

    def change_session(self, action, session_id=None, *, selection=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT session_id FROM proactive_chat_state WHERE id=1').fetchone()[0]
            if action == 'open':
                if db.execute('SELECT 1 FROM proactive_chat_sessions WHERE session_id=?', (session_id,)).fetchone() or db.execute(
                        'UPDATE main_conversation_sessions SET archived=0 WHERE id=? AND work_thread=0', (session_id,)).rowcount != 1:
                    raise KeyError(session_id)
                if selection is not None:
                    self._set_session_model(db, session_id, selection)
            else:
                session_id = None
                if current is not None and action == 'archive':
                    if self._wechat_pinned(db, current):
                        raise StateConflict('微信仍绑定当前会话，请先在微信端切换会话后再归档。')
                    db.execute('UPDATE main_conversation_sessions SET archived=1 WHERE id=?', (current,))
                elif current is not None and action == 'delete':
                    if self._wechat_pinned(db, current):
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

    def _delete_proactive_binding(self, db, session_id):
        current = self._proactive_session(db)
        row = db.execute('''SELECT p.parent_session_id,s.archived
            FROM proactive_chat_sessions p JOIN main_conversation_sessions s ON s.id=p.session_id
            WHERE p.session_id=?''', (session_id,)).fetchone()
        if row is None:
            raise KeyError(session_id)
        if self._wechat_pinned(db, session_id):
            raise StateConflict('微信仍绑定此会话，请先切换微信会话')
        db.execute("""UPDATE main_conversation_generations SET status='interrupted',error=?
            WHERE status='generating' AND proactive_session_id=?""", ('主动聊天会话已删除', session_id))
        parent = row['parent_session_id']
        # 保留会话链的可回退性：删除中间段时，把其子会话接到同一父级，
        # 避免外键 ON DELETE SET NULL 让当前会话丢失更早的有效绑定目标。
        db.execute('UPDATE proactive_chat_sessions SET parent_session_id=? WHERE parent_session_id=?',
                   (parent, session_id))
        self._delete_session(db, session_id)
        if session_id != current:
            return False
        fallback = parent
        while fallback is not None:
            valid = db.execute('''SELECT p.parent_session_id FROM proactive_chat_sessions p
                JOIN main_conversation_sessions s ON s.id=p.session_id
                WHERE p.session_id=? AND s.archived=0''', (fallback,)).fetchone()
            if valid:
                break
            fallback = valid['parent_session_id'] if valid else None
        if fallback is None:
            fallback = db.execute('INSERT INTO main_conversation_sessions DEFAULT VALUES RETURNING id').fetchone()[0]
            self._ensure_proactive_meta(db, fallback, status='active', created_at=self.clock().isoformat())
        else:
            db.execute("""UPDATE proactive_chat_sessions SET status='active',archived_at=NULL
                WHERE session_id=?""", (fallback,))
            db.execute('UPDATE main_conversation_sessions SET archived=0 WHERE id=?', (fallback,))
        state = db.execute('SELECT * FROM proactive_chat_state WHERE id=1').fetchone()
        now = self.clock()
        schedule = dict(state, proactive_session_id=fallback)
        db.execute('''UPDATE proactive_chat_state SET proactive_session_id=?,proactive_read_through=0,
            generation_status='idle',next_due_at=?,companion_revision=companion_revision+1,updated_at=? WHERE id=1''',
                   (fallback, self._due(db, now, schedule), now.isoformat()))
        return True

    def _delete_proactive_session_in_transaction(self, db, session_id):
        self._delete_proactive_binding(db, session_id)

    def delete_proactive_session(self, session_id):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._delete_proactive_binding(db, session_id)

    def fork_main_session_before(self, message_id, *, prompt=None):
        """Create an immutable conversation branch before a user turn.

        The source session and its evidence remain untouched. The new session
        receives only the messages before the selected user turn; the caller
        sends the replacement prompt as a new turn after switching to it.
        """
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            source_session = self._active_session(db)
            target = db.execute("""SELECT id,role,content,created_at,image_count
                FROM main_conversation_messages WHERE id=? AND session_id=?""", (message_id, source_session)).fetchone()
            if target is None:
                raise StateConflict('这条消息不在当前总会话中。')
            user = target
            if target['role'] == 'assistant':
                user = db.execute("""SELECT id,role,content,created_at,image_count
                    FROM main_conversation_messages WHERE session_id=? AND role='user' AND id<?
                    ORDER BY id DESC LIMIT 1""", (source_session, message_id)).fetchone()
            if user is None or user['role'] != 'user':
                raise StateConflict('只能从用户消息开始创建会话分支。')
            replacement = (prompt if prompt is not None else user['content']).strip()
            if not replacement:
                raise StateConflict('新的消息内容不能为空。')
            selected = db.execute('SELECT model_selection FROM main_conversation_sessions WHERE id=?', (source_session,)).fetchone()
            child = db.execute('INSERT INTO main_conversation_sessions(model_selection) VALUES (?) RETURNING id',
                               (selected['model_selection'] if selected else None,)).fetchone()[0]
            history = db.execute("""SELECT role,source,content,created_at,image_count,reference_names
                FROM main_conversation_messages WHERE session_id=? AND id<? ORDER BY id""",
                                 (source_session, user['id'])).fetchall()
            for row in history:
                self._append_message(db, row['role'], row['source'], row['content'], row['created_at'],
                                     image_count=row['image_count'] or 0, reference_names=json.loads(row['reference_names']), session_id=child)
            db.execute("""UPDATE proactive_chat_state SET session_id=?,activity_revision=activity_revision+1,
                updated_at=? WHERE id=1""", (child, self.clock().isoformat()))
            return {'session_id': child, 'source_session_id': source_session, 'prompt': replacement}

    def sessions(self, *, archived=False):
        with self.store.session() as db:
            return [dict(row) for row in db.execute("""SELECT s.id,
                (SELECT max(created_at) FROM main_conversation_messages WHERE session_id=s.id) AS updated_at,
                coalesce(s.custom_title,
                         (SELECT substr(content,1,80) FROM main_conversation_messages
                          WHERE session_id=s.id AND role='user' AND content!='' ORDER BY id LIMIT 1),
                         (SELECT substr(content,1,80) FROM main_conversation_messages
                          WHERE session_id=s.id AND content!='' ORDER BY id LIMIT 1), '总会话') AS title
                FROM main_conversation_sessions s
                WHERE s.archived=? AND s.work_thread=0 AND s.id NOT IN (SELECT session_id FROM proactive_chat_sessions)
                  AND EXISTS (SELECT 1 FROM main_conversation_messages WHERE session_id=s.id)
                ORDER BY updated_at DESC,s.id DESC""", (archived,))]

    def current_session_title(self, *, session_id=None, through=None):
        with self.store.session() as db:
            owner = session_id or self._current(db)
            if not owner:
                return None
            # 两次索引查找，避免每轮按角色排序整段长对话。
            row = db.execute("""SELECT coalesce(
                (SELECT substr(content,1,80) FROM main_conversation_messages
                 WHERE session_id=:owner AND id<=:last AND role='user' AND content!='' ORDER BY id LIMIT 1),
                (SELECT substr(content,1,80) FROM main_conversation_messages
                 WHERE session_id=:owner AND id<=:last AND content!='' ORDER BY id LIMIT 1),
                (SELECT '总会话' FROM main_conversation_messages WHERE session_id=:owner LIMIT 1))""",
                {'owner': owner, 'last': through or 2**63-1}).fetchone()
            return row[0]

    def replay_chat(self, response, owner, *, companion=False, structured=False):
        if 'history_window' not in response:
            return response
        result = dict(response)
        first, last, count = result.pop('history_window')
        rows = self.messages(session_id=owner, proactive_session=companion, display=True,
                             structured=structured, limit=count, before_id=last + 1)
        if len(rows) != count or rows[0]['id'] != first or rows[-1]['id'] != last:
            raise StateConflict('这条请求已完成，原会话记录已变化，不能重复执行。')
        result['messages'] = rows
        if 'session_title' in result:
            result['session_title'] = '主动聊天' if companion else self.current_session_title(session_id=owner, through=last)
        return result

    def handoff_link(self, reply=None):
        with self.store.session() as db:
            db.execute('BEGIN')
            owner = self._current(db)
            number = work_items.focus(db, owner)
            return {'owner': owner or 0, 'number': number, 'reply': reply}

    def link_receipt(self, db, draft, owner, task_id, input_id):
        reply = db.execute('SELECT reply_id FROM main_handoff_replies WHERE draft_id=?', (draft,)).fetchone()
        if not reply:
            return  # Manually composed workbench handoff has no chat reply.
        changed = db.execute("""UPDATE main_conversation_messages SET source='work_receipt',content=?
            WHERE id=? AND session_id=? AND source='reply' AND role='assistant'""",
            (f'已交办任务 #{task_id}。可以随时询问进度。', reply[0], owner))
        if changed.rowcount != 1:
            raise StateConflict('交办回复已变化，请先查看工作进度。')
        db.execute('INSERT INTO main_work_tasks(receipt,task,input_id) VALUES (?,?,?)', (reply[0], task_id, input_id))

    def handoff_input(self, link, prompt):
        def record(db, task_id, session_id, input_id):
            owner = self._current(db)
            if (owner or 0) != link.owner or work_items.focus(db, owner) != link.number:
                raise StateConflict('当前工作已切换，请确认要接着做哪件事，再发一次。')
            if link.reply:
                if not link.draft_id or not link.revision:
                    raise StateConflict('请先确认交办草稿。')
                updated = db.execute("""UPDATE main_conversation_handoff_records
                    SET status='linked', target_task_id=?, updated_at=?
                    WHERE id=? AND source_session_id=? AND status='confirmed' AND updated_at=? AND goal=?
                    AND EXISTS (SELECT 1 FROM main_conversation_messages WHERE id=? AND session_id=?
                                AND role='assistant' AND source='reply'
                                AND EXISTS (SELECT 1 FROM main_handoff_replies r
                                    WHERE r.draft_id=main_conversation_handoff_records.id
                                      AND r.reply_id=main_conversation_messages.id))""",
                    (task_id, self.clock().isoformat(), link.draft_id, owner, link.revision, prompt, link.reply, owner))
                if updated.rowcount != 1:
                    raise StateConflict('交接内容已变化或已经执行，请重新核对。')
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
                db.execute('INSERT INTO main_work_tasks(receipt,task,input_id) VALUES (?,?,?)', (receipt, task_id, input_id))
        return record

    def has_reply(self, owner, message_id):
        with self.store.session() as db:
            return bool(db.execute("""SELECT 1 FROM main_conversation_messages
                WHERE session_id=? AND id=? AND role='assistant' AND source='reply'""",
                (owner, message_id)).fetchone())

    def restore_pending_dispatches(self, runtime):
        """只补回能从原接单回执和输入核实的后台待办，不认领或重放在途任务。"""
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute("""SELECT DISTINCT l.task FROM main_work_tasks l
                JOIN work_dispatch_operations o ON o.receipt=l.receipt AND o.status='accepted'
                JOIN runtime_messages m ON m.id=l.input_id AND m.role='user'
                JOIN runtime_sessions s ON s.id=m.session_id AND s.task_id=l.task AND s.role='executor'
                JOIN runtime_tasks t ON t.id=l.task AND t.mode='interactive'
                WHERE t.status IN ('blocked','awaiting_user') AND t.session_deleted_at IS NULL AND t.session_archived=0
                AND json_extract(o.proposal,'$.action') IN ('current','project','fork','reference')
                AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.type='chat_detached')""").fetchall()
            for row in rows:
                runtime.mark_chat_detached(row['task'], db=db)

    def recover_dispatches(self):
        """仅重建已持久化的接单回执。未提交项不自动执行，也不重跑 Pi。"""
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            interrupted = db.execute("""SELECT request_id,target_json FROM conversation_decisions d
                WHERE d.status='running' AND EXISTS (SELECT 1 FROM work_dispatch_operations o
                WHERE o.request_id=d.request_id)""").fetchall()
            for request in interrupted:
                key = request['request_id']
                rows = db.execute("""SELECT o.*,m.content,m.source,m.created_at,l.task,l.input_id,q.queue_id,d.dispatch_sequence
                    FROM work_dispatch_operations o JOIN main_conversation_messages m ON m.id=o.receipt
                    LEFT JOIN main_work_tasks l ON l.receipt=o.receipt
                    LEFT JOIN work_dispatch_sequences d ON d.owner=m.session_id AND d.task=l.task
                    LEFT JOIN work_receipt_queue q ON q.receipt=o.receipt
                    WHERE o.request_id=? ORDER BY o.position""", (key,)).fetchall()
                messages, results = [], []
                for row in rows:
                    receipt, content, status = row['receipt'], row['content'], row['status']
                    if status == 'proposed':
                        status, content = 'interrupted', '派发在受理前中断，此项未执行，请重新提交此项。'
                        db.execute('UPDATE work_dispatch_operations SET status=? WHERE receipt=?', (status, receipt))
                        db.execute('UPDATE main_conversation_messages SET content=? WHERE id=?', (content, receipt))
                    messages.append(dict(id=receipt, role='assistant', source=row['source'], content=content,
                                         created_at=row['created_at'], image_count=0))
                    results.append(dict(operation_id=f'dispatch:{receipt}', position=row['position'], receipt=receipt,
                                        origin=row['origin'], status=status, task_id=row['task'], input_id=row['input_id'],
                                        dispatch_sequence=row['dispatch_sequence'],
                                        queue_id=row['queue_id'], started=row['task'] is not None, message=content))
                response = dict(request_id=key, decision_id=key, idempotency_key=key, recovered=True,
                                target=json.loads(request['target_json']), message_id=messages[0]['id'],
                                messages=messages, work_operations=results, conversation_space='main',
                                session_kind='main_conversation')
                if len(results) == 1:
                    response['work_task'] = results[0]
                db.execute("""UPDATE conversation_decisions SET status='completed',completed_at=CURRENT_TIMESTAMP,
                    decision_json=?,response_json=? WHERE request_id=? AND status='running'""",
                    (json.dumps({'recovered': True}), json.dumps(response, ensure_ascii=False), key))

    def dispatch_operations(self, request_id):
        with self.store.session() as db:
            return [dict(operation_id=f"dispatch:{row['receipt']}", receipt=row['receipt'],
                         position=row['position'], origin=row['origin'], proposal=json.loads(row['proposal']),
                         status=row['status']) for row in db.execute("""SELECT * FROM work_dispatch_operations
                         WHERE request_id=? ORDER BY position""", (request_id,))]

    def resolve_dispatch(self, receipt, status, message, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.execute("""UPDATE work_dispatch_operations SET status=?
                    WHERE receipt=? AND status='proposed'""", (status, receipt)).rowcount:
                raise StateConflict('操作已处理，请查看原回执。')
            db.execute('UPDATE main_conversation_messages SET content=? WHERE id=?', (message, receipt))

    def finish_work_control(self, receipt, task_id, message, *, accepted, confirmation, action):
        with self.store.session() as db:
            if not db.execute("""UPDATE main_conversation_messages SET content=?
                    WHERE id=? AND session_id=? AND role='assistant' AND source='reply'""",
                    (message, confirmation['reply_message_id'], confirmation['session_id'])).rowcount:
                raise StateConflict('会话已变化，请重新核对操作。')
            changed = db.execute("""UPDATE work_dispatch_operations SET status=?
                WHERE receipt=? AND status='waiting' AND json_extract(proposal,'$.action')='manage_work'""",
                ('accepted' if accepted else 'rejected', receipt)).rowcount
            if changed or action in {'pause', 'resume', 'cancel', 'retry'}:
                # 单项控制同样消费一次性确认，不能继续展示可执行的旧确认指令。
                db.execute("""UPDATE main_conversation_messages SET content=? WHERE id=? AND session_id=?
                           AND source='reply' AND role='assistant'""",
                           (f'回执 #{receipt} 已处理。{message}', receipt, confirmation['session_id']))

    def standing_work_context(self, origin, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as conn:
            if db is None:
                conn.execute('BEGIN')
            row = conn.execute("""SELECT session_id,content FROM main_conversation_messages
                WHERE id=? AND role='user' AND session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)""",
                (origin,)).fetchone()
            return work_identity.standing_context(conn, row[0], origin, row[1]) if row else []

    def named_work_context(self, origin, task, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as conn:
            if db is None:
                conn.execute('BEGIN')
            row = conn.execute("""SELECT session_id FROM main_conversation_messages
                WHERE id=? AND role='user' AND session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)""",
                (origin,)).fetchone()
            return work_identity.requirement_context(conn, row[0], task) if row else None

    @staticmethod
    def previous_dispatch(db, receipt=None, *, origin=None):
        """上一个用户轮次实际受理的唯一工作，不以全局任务顺序或异步完工时间推断。"""
        if origin is None:
            row = db.execute('SELECT origin FROM work_dispatch_operations WHERE receipt=?', (receipt,)).fetchone()
            if not row:
                return None
            origin = row[0]
        rows = db.execute("""SELECT l.task FROM main_conversation_messages u
            JOIN work_dispatch_operations prior ON prior.origin=(SELECT max(id) FROM main_conversation_messages
                WHERE session_id=u.session_id AND role='user' AND id<u.id)
            JOIN main_conversation_messages r ON r.id=prior.receipt AND r.session_id=u.session_id AND r.id<u.id
            LEFT JOIN main_work_tasks l ON l.receipt=r.id AND prior.status='accepted'
            WHERE u.id=? AND u.role='user' LIMIT 2""", (origin,)).fetchall()
        if rows:
            return rows[0][0] if len(rows) == 1 else None
        # 点选澄清卡时原派发才被受理，选择轮没有新的派发。只认紧邻的同会话
        # 用户轮次和结构化确认，不能从提示文字、完成时间或全局最近任务推断。
        rows = db.execute("""WITH turn AS (
            SELECT u.session_id,u.id AS stop,(SELECT max(id) FROM main_conversation_messages
                WHERE session_id=u.session_id AND role='user' AND id<u.id) AS start
            FROM main_conversation_messages u WHERE u.id=? AND u.role='user')
            SELECT l.task FROM turn JOIN main_conversation_messages ack ON ack.session_id=turn.session_id
                AND ack.id>turn.start AND ack.id<turn.stop AND ack.role='assistant' AND ack.source='reply'
            JOIN conversation_decisions d ON json_extract(d.response_json,'$.message_id')=ack.id
            JOIN work_dispatch_operations prior ON prior.receipt=json_extract(d.response_json,'$.work_task.receipt')
                AND prior.status='accepted' AND prior.receipt<turn.start
            JOIN main_conversation_messages r ON r.id=prior.receipt AND r.session_id=turn.session_id
            JOIN main_work_tasks l ON l.receipt=r.id AND l.task=json_extract(d.response_json,'$.work_task.task_id')
            WHERE d.entry='desktop' AND d.status='completed' AND json_valid(d.response_json)
                AND json_extract(d.response_json,'$.work_task.task_id') IS NOT NULL
                AND json_extract(d.target_json,'$.conversation_id')=turn.session_id LIMIT 2""", (origin,)).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    def direct_work_candidates(self, receipt, *, connection=None):
        """从受理入口重算候选，不使用模型提供的会话或权限范围。"""
        if connection is None:
            with self.store.session() as db:
                return self.direct_work_candidates(receipt, connection=db)
        binding = connection.execute('''SELECT m.session_id, d.entry FROM main_conversation_messages m
            LEFT JOIN work_dispatch_operations o ON o.receipt=m.id
            LEFT JOIN conversation_decisions d USING(request_id) WHERE m.id=?''', (receipt,)).fetchone()
        if not binding:
            return []
        return self.session_work_candidates(binding[0], connection, local_main=binding[1] == 'desktop')

    @staticmethod
    def session_work_candidates(owner, connection, *, local_main=False):
        shared = work_identity.local_tasks(connection, owner) if local_main else {}
        # 排队也会在同一事务绑定回执，但不一定更新任务时间或生成结果。
        rows = connection.execute(f"""SELECT t.id, t.status, p.directory, t.updated_at,
                    coalesce({SessionInputs.DESIRED_SQL}, count(l.receipt)) AS dispatch_revision,
                    (SELECT d.dispatch_sequence FROM work_dispatch_sequences d
                     WHERE d.owner=? AND d.task=t.id LIMIT 1) AS dispatch_sequence,
                    (SELECT max(id) FROM runtime_events WHERE task_id=t.id AND type='user_message') AS input_event_id,
                    (SELECT state FROM runtime_permissions WHERE task_id=t.id) AS permission_state,
                    coalesce(t.session_name, substr({SessionInputs.TITLE_GOAL_SQL},1,4097)) AS title,
                    (SELECT version FROM runtime_artifacts WHERE task_id=t.id AND kind='runtime_response'
                     ORDER BY id DESC LIMIT 1) AS latest_version,
                    (SELECT id FROM runtime_sessions WHERE task_id=t.id AND role='executor'
                     ORDER BY attempt DESC,id DESC LIMIT 1) AS worker_id
                FROM main_conversation_messages m
                JOIN main_work_tasks l ON l.receipt=m.id
                JOIN runtime_tasks t ON t.id=l.task
                JOIN runtime_project_sessions p ON p.task_id=t.id
                WHERE ((m.session_id=? AND {work_identity.OWN_TASK_SQL}) OR l.task IN (SELECT value FROM json_each(?)))
                    AND t.session_deleted_at IS NULL AND t.session_archived=0
                    AND t.mode='interactive' GROUP BY t.id ORDER BY t.id""", (owner, owner, json.dumps(list(shared))))
        candidates = []
        for row in rows:
            item = dict(row)
            if link := shared.get(row['id']):
                item.update(work_id=link['work_id'], work_revision=link['work_revision'],
                            display_title=link['display_title'])
            candidates.append(item)
        return candidates

    @staticmethod
    def link_direct_work_receipt(db, message_id, task_id, *, input_id=None, queue_id=None):
        """随 Runtime 输入一起提交，避免执行先结束、回执后绑定。"""
        if (input_id is None) == (queue_id is None):
            raise StateConflict('工作回执需要唯一的输入或排队记录。')
        if queue_id is not None:
            queued = db.execute("""SELECT task_revision FROM runtime_input_queue WHERE id=? AND task_id=?
                                 AND status='queued'""", (queue_id, task_id)).fetchone()
            if not queued:
                raise StateConflict('排队输入与任务不匹配。')
            text = f'任务 #{task_id} 第 {queued[0]} 版要求已排队，尚未生效。将按接收顺序处理。'
        else:
            text = f'已受理任务 #{task_id}。'
        updated = db.execute("""UPDATE main_conversation_messages SET content=?
            WHERE id=? AND role='assistant' AND source='reply'
            AND NOT EXISTS (SELECT 1 FROM main_work_tasks WHERE receipt=?)
            AND NOT EXISTS (SELECT 1 FROM work_dispatch_operations WHERE receipt=? AND status!='proposed')""",
            (text, message_id, message_id, message_id))
        if not updated.rowcount:
            raise StateConflict('工作回执不存在或已经绑定。')
        db.execute("UPDATE work_dispatch_operations SET status='accepted' WHERE receipt=? AND status='proposed'",
                   (message_id,))
        db.execute('INSERT INTO main_work_tasks(receipt,task,input_id) VALUES (?,?,?)',
                   (message_id, task_id, input_id))
        work_identity.accepted(db, message_id, task_id)
        operation = db.execute("""SELECT r.session_id,o.origin,r.created_at FROM work_dispatch_operations o
            JOIN main_conversation_messages r ON r.id=o.receipt
            JOIN main_conversation_messages u ON u.id=o.origin AND u.session_id=r.session_id AND u.role='user'
            WHERE o.receipt=? AND o.status='accepted'
              AND json_extract(o.proposal,'$.action') IN ('current','project','reference','fork')""", (message_id,)).fetchone()
        if operation:
            owner, origin, created = operation
            if not db.execute("SELECT 1 FROM work_dispatch_sequences WHERE owner=? AND task=?",
                              (owner, task_id)).fetchone():
                db.execute("""INSERT INTO work_dispatch_counters VALUES (?,1)
                    ON CONFLICT(owner) DO UPDATE SET last_sequence=last_sequence+1""", (owner,))
                db.execute("""INSERT INTO work_dispatch_sequences(owner,task,dispatch_sequence,origin,first_receipt,created_at)
                    SELECT owner,?,last_sequence,?,?,? FROM work_dispatch_counters WHERE owner=?""",
                    (task_id, origin, message_id, created, owner))
        if queue_id is not None:
            db.execute('INSERT INTO work_receipt_queue(receipt,queue_id) VALUES (?,?)', (message_id, queue_id))

        return db.execute("""SELECT d.dispatch_sequence FROM main_conversation_messages r
            LEFT JOIN work_dispatch_sequences d ON d.owner=r.session_id AND d.task=? WHERE r.id=?""",
            (task_id, message_id)).fetchone()[0]

    def pending_work_results(self):
        """只枚举已结束但未写回的确切输入，恢复时不提交任务或发送渠道通知。"""
        with self.store.session() as db:
            return [dict(row) for row in db.execute("""SELECT DISTINCT l.task AS task_id, m.session_id,
                    m.id AS input_id, t.status, a.reason
                FROM main_work_tasks l JOIN main_conversation_messages r ON r.id=l.receipt
                LEFT JOIN work_receipt_queue rq ON rq.receipt=l.receipt
                LEFT JOIN runtime_input_queue q ON q.id=rq.queue_id AND q.task_id=l.task
                JOIN runtime_messages m ON m.id=coalesce(l.input_id,q.runtime_message_id) AND m.role='user'
                JOIN runtime_sessions s ON s.id=m.session_id AND s.task_id=l.task AND s.role='executor'
                JOIN runtime_attempts a ON a.id=s.attempt_id
                JOIN runtime_tasks t ON t.id=l.task AND t.status=s.status AND t.session_deleted_at IS NULL
                WHERE r.source='reply' AND r.role='assistant'
                    AND t.status IN ('completed','failed','cancelled','interrupted','context_limit','output_limit','iteration_limit','blocked','awaiting_user')""")]

    def work_receipt_messages(self, task_id, *, input_id=None, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if input_id is None:
                query = """SELECT receipt FROM main_work_tasks l
                    JOIN main_conversation_messages m ON m.id=l.receipt
                    WHERE l.task=? AND m.role='assistant' AND m.source='reply' ORDER BY l.receipt"""
                args = (task_id,)
            else:
                query = """SELECT l.receipt FROM main_work_tasks l
                    JOIN main_conversation_messages m ON m.id=l.receipt
                    LEFT JOIN work_receipt_queue rq ON rq.receipt=l.receipt
                    LEFT JOIN runtime_input_queue q ON q.id=rq.queue_id
                    WHERE l.task=? AND m.role='assistant' AND m.source='reply'
                      AND coalesce(l.input_id,q.runtime_message_id)=? ORDER BY l.receipt"""
                args = (task_id, input_id)
            return [row['receipt'] for row in db.execute(query, args)]

    def deliver_work_result(self, db, task_id, input_id, text, notice, *, provisional=False, outcome=None, artifact=None):
        """原位更新每个派发槽位，同一输入在每个原会话只追加一次状态通知。"""
        owners = {}
        for receipt in self.work_receipt_messages(task_id, input_id=input_id, db=db):
            if provisional:
                # 等待审批或补授权时保留输入绑定；重启重放相同状态不重复通知。
                changed = db.execute("""UPDATE main_conversation_messages SET content=?
                    WHERE id=? AND source='reply' AND content<>?""", (text, receipt, text)).rowcount
                if outcome is not None:
                    # 文案更新不是新事件。旧库只认同会话、本次结束之后已有的完全相同通知。
                    previous = db.execute('SELECT outcome FROM work_notice_outcomes WHERE receipt=?',
                                          (receipt,)).fetchone()
                    if previous and previous[0] == outcome:
                        continue
                    db.execute('INSERT OR REPLACE INTO work_notice_outcomes VALUES (?,?)', (receipt, outcome))
                    if not previous and db.execute("""SELECT 1 FROM main_conversation_messages n
                        JOIN main_conversation_messages r ON r.session_id=n.session_id
                        JOIN runtime_events e ON e.id=? AND e.task_id=?
                        WHERE r.id=? AND n.id>r.id AND n.source='work_notice' AND n.content=?
                          AND julianday(n.created_at)>=julianday(e.created_at) LIMIT 1""",
                        (outcome, task_id, receipt, notice)).fetchone():
                        continue
            else:
                changed = self.record_work_receipt(receipt, text, db=db, task_id=task_id, input_id=input_id)
            if changed:
                owner = db.execute("""SELECT s.id FROM main_conversation_messages m
                    JOIN main_conversation_sessions s ON s.id=m.session_id
                    WHERE m.id=? AND s.archived=0""", (receipt,)).fetchone()
                if owner:
                    owners.setdefault(owner['id'], receipt)
        for owner, receipt in sorted(owners.items()):
            message = self._append_message(db, 'assistant', 'work_notice', notice, self.clock().isoformat(), session_id=owner)
            work_notices.record(db, message, receipt, task_id, outcome, artifact)

    def record_calendar_notice(self, db, owner, text):
        # 与期次结果同事务，未绑定、已归档的会话不转发给当前会话。通知不进入模型上下文。
        try:
            self.require_main_session(owner, db=db)
        except StateConflict:
            return
        self._append_message(db, 'assistant', 'work_notice', text, self.clock().isoformat(), session_id=owner)

    def record_work_receipt(self, message_id, text, *, db=None, task_id=None, input_id=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            updated = db.execute("""UPDATE main_conversation_messages SET source='work_receipt', content=?
                WHERE id=? AND role='assistant' AND source='reply'""", (text, message_id))
            if updated.rowcount and task_id:
                db.execute('INSERT OR REPLACE INTO main_work_tasks(receipt,task,input_id) VALUES (?,?,?)', (message_id, task_id, input_id))
            return updated.rowcount == 1

    def message(self, message_id):
        with self.store.session() as db:
            row = db.execute('''SELECT m.id,m.role,m.source,coalesce(l.content,m.content) AS content,m.created_at,m.image_count
                FROM main_conversation_messages m LEFT JOIN local_reply_receipts l ON l.message=m.id
                WHERE m.id=? AND m.session_id=(SELECT session_id FROM proactive_chat_state WHERE id=1)''', (message_id,)).fetchone()
            return dict(row) if row is not None else None

    def prediction_context(self, owner):
        """输入补全不继承记忆授权、工作交接或本机回执。返回可在调用后复核的快照。"""
        if not owner:
            return []
        with self.store.session() as db:
            db.execute('BEGIN')
            rows = db.execute(f"""SELECT m.id,m.role,coalesce(c.replacement,m.content) AS content
                FROM (SELECT id,session_id,source,role,content FROM main_conversation_messages
                      WHERE session_id=? AND source!='work_notice' ORDER BY id DESC LIMIT 24) m
                JOIN main_conversation_sessions s ON s.id=m.session_id AND s.archived=0
                LEFT JOIN main_work_changes c ON c.owner=m.session_id AND c.message=m.id
                WHERE m.source IN ('user','reply') AND {work_dreams.WORK_EVIDENCE}
                  AND NOT EXISTS (SELECT 1 FROM local_reply_receipts WHERE message=m.id)
                  AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions WHERE session_id=m.session_id)
                  AND coalesce(c.replacement,'x')!='' ORDER BY m.id""", (owner,))
            return SourceFilter.load(db).history([dict(row) for row in rows])[-12:]

    def messages(self, *, limit=None, before_id=None, session_id=None, proactive_session=False, display=False, include_notices=True, structured=False):
        """Return visible conversation messages, optionally paging backwards by message id.

        ``limit`` and ``before_id`` are presentation concerns. Agent context callers keep
        the existing unbounded behaviour, while clients can load a bounded recent window
        without changing the stored conversation or model context.
        """
        with self.store.session() as db:
            if proactive_session:
                if session_id is None:
                    session_id = self._proactive_session(db) or 0
                elif not db.execute('SELECT 1 FROM proactive_chat_sessions WHERE session_id=?', (session_id,)).fetchone():
                    raise KeyError(session_id)
            elif session_id:
                self.require_main_session(session_id, db=db, allow_work=True, allow_archived=True)
            content = ('coalesce((SELECT content FROM local_reply_receipts WHERE message=main_conversation_messages.id),content)'
                       if display else 'content')
            labels = ',reference_names' if structured and display and not proactive_session else ''
            visible = f"""SELECT id,role,source,{content} AS content,created_at,image_count{labels} FROM main_conversation_messages
                WHERE session_id=coalesce(?,(SELECT session_id FROM proactive_chat_state WHERE id=1))"""
            params = [session_id]
            if not display:
                visible += " AND (content!='' OR NOT EXISTS (SELECT 1 FROM local_reply_receipts WHERE message=main_conversation_messages.id))"
            if before_id is not None:
                visible += ' AND id<?'
                params.append(before_id)
            if not include_notices:
                visible += " AND source!='work_notice'"
            if limit is not None:
                visible += ' ORDER BY id DESC LIMIT ?'
                params.append(limit)
            else:
                visible += ' ORDER BY id'
            rows = [dict(row) for row in db.execute(visible, params)]
            if limit is not None:
                rows.reverse()
            if structured and display and not proactive_session:
                for row in rows:
                    if names := json.loads(row.pop('reference_names')):
                        row['reference_names'] = names
                attach_receipts(db, rows, include_expired=True)
                attach_choices(db, rows)
                attach_lookups(db, rows, self.notice_failure)
                attach_confirmations(db, rows)
                if self.notice_failure:
                    work_notices.attach_failures(db, rows, self.notice_failure)
            return rows

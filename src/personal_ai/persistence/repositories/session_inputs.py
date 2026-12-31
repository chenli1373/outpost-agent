"""按 SQLite 接收顺序排列同一任务的输入。外部渠道仅保留引用。"""

import json
from contextlib import nullcontext
from hashlib import sha256

from ..database import StateConflict


class SessionInputs:
    # t 是任务行。草稿和撤回保留原编号，但不再是待执行的要求。
    DESIRED_SQL = """coalesce((SELECT max(q.task_revision) FROM runtime_input_queue q
                      WHERE q.task_id=t.id AND q.status='queued' AND q.source='local'), t.input_revision)"""

    # 原始 goal 留作历史证据。重建后只取最近一次重建的用户原文，不取拼接过的
    # content（其中可能有摘录、目录和授权说明），也不回退到已排除的旧目标。
    TITLE_GOAL_SQL = """coalesce((SELECT coalesce((SELECT nullif(trim(m.input_text),'')
        FROM runtime_messages m WHERE m.session_id=e.session_id AND m.role='user'
        ORDER BY m.id LIMIT 1), '已调整材料范围的任务') FROM runtime_events e
        WHERE e.task_id=t.id AND e.type='material_scope_reset' ORDER BY e.id DESC LIMIT 1), t.goal)"""

    # 旧库缺少当前版本时，升级校验和新输入都须避开已有输入、已登记的版本。
    # 这个下界只用于防止重放，不反推旧结果或审批对应的版本。
    REVISION_FLOOR_SQL = """coalesce(t.input_revision, (
        SELECT max(count(*), coalesce(max(CASE WHEN json_valid(detail) THEN
            CASE WHEN json_type(detail,'$.task_revision')='integer'
                 THEN json_extract(detail,'$.task_revision') END END), 0))
        FROM runtime_events WHERE task_id=t.id AND type='user_message'))"""

    @classmethod
    def next_revision(cls, db, task_id):
        # 隔离的异常草稿原样保留，但文本、小数等不能参与 SQLite 的 max 或加法。
        return db.execute(f"""SELECT 1 + max({cls.REVISION_FLOOR_SQL},
                coalesce((SELECT max(task_revision) FROM runtime_input_queue
                          WHERE task_id=t.id AND typeof(task_revision)='integer'),0))
                FROM runtime_tasks t WHERE t.id=?""", (task_id,)).fetchone()[0]

    def __init__(self, store):
        self.store = store
        with store.session() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runtime_input_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL REFERENCES runtime_tasks(id) ON DELETE CASCADE,
                    session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
                    source TEXT NOT NULL, request_id TEXT NOT NULL,
                    prompt TEXT, digest TEXT, status TEXT NOT NULL DEFAULT 'queued',
                    UNIQUE(source, request_id)
                );
                CREATE INDEX IF NOT EXISTS runtime_input_order
                    ON runtime_input_queue(task_id,id) WHERE status='queued';
            """)
            columns = {row['name'] for row in db.execute('PRAGMA table_info(runtime_input_queue)')}
            if 'task_revision' not in columns:
                db.execute('ALTER TABLE runtime_input_queue ADD COLUMN task_revision INTEGER')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS runtime_queue_revision ON runtime_input_queue(task_id,task_revision)')
            if 'runtime_message_id' not in columns:
                db.execute('ALTER TABLE runtime_input_queue ADD COLUMN runtime_message_id INTEGER')
            db.execute('CREATE INDEX IF NOT EXISTS runtime_input_runtime_message ON runtime_input_queue(runtime_message_id)')
            db.execute('BEGIN IMMEDIATE')
            # 独立入口没有总会话回执；已有回执则必须与队列指向同一任务，且尚未绑定输入。
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
                db.execute("""UPDATE runtime_input_queue SET status='draft'
                    WHERE status='queued' AND source='local' AND id IN (
                        SELECT q.id FROM work_receipt_queue r JOIN runtime_input_queue q ON q.id=r.queue_id
                        LEFT JOIN main_work_tasks l ON l.receipt=r.receipt
                        WHERE q.status='queued' AND q.source='local'
                          AND (l.task IS NOT q.task_id OR l.input_id IS NOT NULL)
                    )""")
            # 旧队列不能凭目录或最新会话推断归属。异常项仅转为可取回草稿。
            invalid = []
            for row in db.execute("""SELECT q.*,s.task_id AS worker_task,s.role,
                    (SELECT id FROM runtime_sessions WHERE task_id=q.task_id AND role='executor'
                     ORDER BY attempt DESC,id DESC LIMIT 1) AS current_worker
                    FROM runtime_input_queue q LEFT JOIN runtime_sessions s ON s.id=q.session_id
                    WHERE q.status='queued' AND q.source='local'"""):
                if (row['worker_task'] != row['task_id'] or row['role'] != 'executor'
                        or row['current_worker'] != row['session_id'] or row['runtime_message_id'] is not None
                        or not row['prompt'] or sha256(row['prompt'].encode()).hexdigest() != row['digest']):
                    invalid.append((row['id'],))
            db.executemany("UPDATE runtime_input_queue SET status='draft' WHERE id=? AND status='queued'", invalid)

            # 旧队列可以按接收顺序给末尾未编号的输入分配版本，但不能把早于已编号
            # 输入的空版本补成更大版本。顺序冲突时保留本任务的草稿，不重排或重放。
            db.execute(f"""WITH ordered AS (
                    SELECT q.task_id,q.task_revision AS revision,{self.REVISION_FLOOR_SQL} AS current_revision,
                        lag(q.task_revision,1,0) OVER (PARTITION BY q.task_id ORDER BY q.id) AS previous
                    FROM runtime_input_queue q JOIN runtime_tasks t ON t.id=q.task_id WHERE q.status='queued'
                ) UPDATE runtime_input_queue SET status='draft'
                WHERE status='queued' AND source='local' AND task_id IN (
                    SELECT task_id FROM ordered WHERE revision IS NOT NULL AND
                        (typeof(revision)!='integer' OR revision<=current_revision
                         OR previous IS NULL OR revision<=previous)
                )""")
            for number, task in db.execute("""SELECT id,task_id FROM runtime_input_queue
                    WHERE status='queued' AND task_revision IS NULL ORDER BY id""").fetchall():
                db.execute('UPDATE runtime_input_queue SET task_revision=? WHERE id=?',
                           (self.next_revision(db, task), number))
            self._sync_receipts(db, ('draft', 'withdrawn'))

    @staticmethod
    def _sync_receipts(db, statuses, *, task_id=None, number=None):
        """与队列状态同事务更新原回执。独立 Runtime 无总会话表。"""
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
            return
        descriptions = {
            'draft': '补充要求未生效，已保留为草稿，请核对后重新提交。',
            'withdrawn': '补充要求已撤回，未生效。',
            'accepted': '补充要求已进入工作会话，等待执行结果。',
        }
        for status in statuses:
            db.execute("""UPDATE main_conversation_messages AS m
                SET content='任务 #' || q.task_id || ' 的' || :description
                FROM work_receipt_queue r JOIN runtime_input_queue q ON q.id=r.queue_id
                JOIN main_work_tasks l ON l.receipt=r.receipt AND l.task=q.task_id AND l.input_id IS NULL
                WHERE m.id=r.receipt AND m.source='reply' AND m.role='assistant'
                  AND q.source='local' AND q.status=:status
                  AND (:task IS NULL OR q.task_id=:task) AND (:number IS NULL OR q.id=:number)
                  AND m.content != '任务 #' || q.task_id || ' 的' || :description""",
                dict(description=descriptions[status], status=status, task=task_id, number=number))

    @staticmethod
    def first(db, task_id):
        return db.execute("""SELECT * FROM runtime_input_queue
            WHERE task_id=? AND status='queued' ORDER BY id LIMIT 1""", (task_id,)).fetchone()

    @staticmethod
    def _session(db, task_id):
        row = db.execute("""SELECT s.id FROM runtime_sessions s JOIN runtime_tasks t ON t.id=s.task_id
            WHERE t.id=? AND t.mode='interactive' AND t.session_archived=0 AND t.session_deleted_at IS NULL
            AND s.role='executor' ORDER BY s.attempt DESC,s.id DESC LIMIT 1""", (task_id,)).fetchone()
        if row is None:
            raise StateConflict('请先打开可用的交互会话')
        return row['id']

    def enqueue(self, task_id, request_id, prompt, *, record_queue=None, validate_target=None):
        digest = sha256(prompt.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT * FROM runtime_input_queue WHERE source='local' AND request_id=?""",
                             (request_id,)).fetchone()
            if row:
                if row['task_id'] != task_id or row['digest'] != digest:
                    raise StateConflict('排队编号已用于其他输入')
                return {'id': row['id'], 'status': row['status']}
            session = self._session(db, task_id)
            task = db.execute('SELECT status FROM runtime_tasks WHERE id=?', (task_id,)).fetchone()
            if task['status'] not in ('running', 'completed') or self.store.active_multiturn_replay(db, task_id):
                raise StateConflict('请先处理当前会话的待办，再发送消息')
            if validate_target is not None:
                validate_target(db)
            number = db.execute("""INSERT INTO runtime_input_queue(task_id,session_id,source,request_id,prompt,digest,task_revision)
                VALUES (?,?,'local',?,?,?,?)""", (task_id, session, request_id, prompt, digest, self.next_revision(db, task_id))).lastrowid
            if record_queue is not None:
                record_queue(db, number)
            return {'id': number, 'status': 'queued'}

    @staticmethod
    def show_input_state(db, task_id, input_id, revision, *, paused=False, applied=True, waiting=None, acquired=False):
        if not input_id:
            return
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
            return
        requirement = f'第 {revision} 版要求' if revision else '本轮要求'
        if paused:
            state = f'已暂停，{requirement}尚未完成。'
        elif waiting:
            state = f'{requirement}已排队，{waiting}。'
        elif acquired and not applied:
            state = f'已开始准备处理{requirement}。'
        elif applied:
            state = f'已采用{requirement}，正在处理。'
        else:
            state = f'已恢复，等待处理{requirement}。'
        db.execute("""UPDATE main_conversation_messages SET content=?
            WHERE source='reply' AND role='assistant' AND id IN (
                SELECT l.receipt FROM main_work_tasks l LEFT JOIN work_receipt_queue r ON r.receipt=l.receipt
                LEFT JOIN runtime_input_queue q ON q.id=r.queue_id AND q.task_id=l.task
                WHERE l.task=? AND coalesce(l.input_id,q.runtime_message_id)=?)""",
            (f'任务 #{task_id} {state}', task_id, input_id))

    def reserve_external(self, db, task_id, request_id):
        session = self._session(db, task_id)
        db.execute("""INSERT INTO runtime_input_queue(task_id,session_id,source,request_id,task_revision)
            VALUES (?,?,'external',?,?) ON CONFLICT(source,request_id) DO NOTHING""",
            (task_id, session, request_id, self.next_revision(db, task_id)))

    @staticmethod
    def release_external(db, request_id):
        db.execute("DELETE FROM runtime_input_queue WHERE source='external' AND request_id=?", (request_id,))

    def has_pending(self, task_id):
        with self.store.session() as db:
            return self.first(db, task_id) is not None

    @staticmethod
    def draft_summary(db, task_id, owner):
        # 只报告本机会话可核对的唯一回执。旧队列可能错绑，不能借任务编号披露草稿正文。
        count, receipt = db.execute("""SELECT count(*), max(m.id) FROM runtime_input_queue q
            JOIN runtime_sessions s ON s.id=q.session_id AND s.task_id=q.task_id AND s.role='executor'
            JOIN work_receipt_queue r ON r.queue_id=q.id
            JOIN main_work_tasks l ON l.receipt=r.receipt AND l.task=q.task_id AND l.input_id IS NULL
            JOIN main_conversation_messages m ON m.id=r.receipt AND m.session_id=?
            WHERE q.task_id=? AND q.source='local' AND q.status='draft' AND q.runtime_message_id IS NULL
              AND m.source='reply' AND m.role='assistant'
              AND NOT EXISTS (SELECT 1 FROM work_receipt_queue x WHERE x.queue_id=q.id AND x.receipt!=r.receipt)
              AND NOT EXISTS (SELECT 1 FROM main_work_changes c WHERE c.owner=m.session_id AND c.message=m.id)""",
            (owner, task_id)).fetchone()
        return {'count': count, 'latest_receipt': receipt} if count else None

    def pending(self, task_id):
        with self.store.session() as db:
            return [dict(row) for row in db.execute("""SELECT id,source,status,prompt FROM runtime_input_queue
                WHERE task_id=? AND status IN ('queued','draft') ORDER BY id""", (task_id,))]

    def withdraw(self, task_id, number):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT prompt FROM runtime_input_queue WHERE task_id=? AND id=?
                AND source='local' AND status IN ('queued','draft')""", (task_id, number)).fetchone()
            if row is None:
                raise StateConflict('这条消息已开始处理或不属于电脑端')
            db.execute("UPDATE runtime_input_queue SET status='withdrawn',prompt=NULL WHERE id=?", (number,))
            self._sync_receipts(db, ('withdrawn',), number=number)
            return row['prompt']

    @staticmethod
    def close_previous_receipt(db, task_id, session_id, *, superseded=False, interrupted=False, completed_tools=()):
        """新输入已绑定；只收口上一轮提问或未执行的要求，不让恢复流程再次把它列为待办。"""
        db.execute("""UPDATE main_conversation_messages SET source='work_receipt',content=?
            WHERE role='assistant' AND source='reply' AND id IN (
                SELECT l.receipt FROM main_work_tasks l
                LEFT JOIN work_receipt_queue r ON r.receipt=l.receipt
                LEFT JOIN runtime_input_queue q ON q.id=r.queue_id AND q.task_id=l.task
                WHERE l.task=? AND coalesce(l.input_id,q.runtime_message_id)=(
                    SELECT json_extract(detail,'$.input_id') FROM runtime_events
                    WHERE task_id=? AND session_id=? AND type='user_message' ORDER BY id DESC LIMIT 1))""",
            (f'任务 #{task_id} 上一版已完成 {len(completed_tools)} 次工具调用，操作未撤销。已停止旧版后续生成。' if completed_tools else
             f'任务 #{task_id} 已按修改请求停止上一版生成，未交付该版结果。' if interrupted else
             f'任务 #{task_id} 本版未单独执行，已并入后续要求。' if superseded else
             f'任务 #{task_id} 已收到补充，进展请查看该任务的最新回执。', task_id, task_id, session_id))

    @staticmethod
    def rebind_approval(db, task_id, previous, current):
        """覆盖审批只续接原输入未收口的回执，不转移其他轮次或已经交付的结果。"""
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
            return
        db.execute("""UPDATE main_work_tasks SET input_id=? WHERE task=? AND receipt IN (
            SELECT l.receipt FROM main_work_tasks l JOIN main_conversation_messages m ON m.id=l.receipt
            LEFT JOIN work_receipt_queue r ON r.receipt=l.receipt
            LEFT JOIN runtime_input_queue q ON q.id=r.queue_id AND q.task_id=l.task
            WHERE l.task=? AND coalesce(l.input_id,q.runtime_message_id)=?
              AND m.role='assistant' AND m.source='reply')""", (current, task_id, task_id, previous))
        SessionInputs.show_input_state(db, task_id, current, None, applied=False)

    def has_work_receipt(self, task_id, session_id, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
                return False
            return bool(db.execute("""SELECT 1 FROM main_work_tasks l
                LEFT JOIN work_receipt_queue r ON r.receipt=l.receipt
                LEFT JOIN runtime_input_queue q ON q.id=r.queue_id AND q.task_id=l.task
                WHERE l.task=? AND coalesce(l.input_id,q.runtime_message_id)=(
                    SELECT json_extract(detail,'$.input_id') FROM runtime_events
                    WHERE task_id=? AND session_id=? AND type='user_message' ORDER BY id DESC LIMIT 1)
                LIMIT 1""", (task_id, task_id, session_id)).fetchone())

    @staticmethod
    def is_work_edit(db, head, input_id):
        """只合并同一总会话交办的修改；渠道占位和显式下一轮输入都不能越过。"""
        if head['source'] != 'local' or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
            return False
        return bool(db.execute("""SELECT 1 FROM work_receipt_queue q
            JOIN main_work_tasks n ON n.receipt=q.receipt AND n.task=? AND n.input_id IS NULL
            JOIN main_conversation_messages m ON m.id=n.receipt AND m.source='reply'
            LEFT JOIN work_dispatch_operations o ON o.receipt=n.receipt
            JOIN main_conversation_messages p ON p.session_id=m.session_id AND p.source='reply'
            JOIN main_work_tasks a ON a.receipt=p.id AND a.task=n.task
            LEFT JOIN work_receipt_queue r ON r.receipt=a.receipt
            LEFT JOIN runtime_input_queue i ON i.id=r.queue_id AND i.task_id=a.task
            WHERE q.queue_id=? AND coalesce(a.input_id,i.runtime_message_id)=?
              AND json_extract(o.proposal,'$.replace_current') IS NOT 0 LIMIT 1""",
            (head['task_id'], head['id'], input_id)).fetchone())

    def batch_item(self, queue_id, task_id, *, db=None):
        item = self.queued_operation(queue_id, task_id, db=db)
        return item if item and 'kind' in item else None

    def queued_operation(self, queue_id, task_id, *, db=None):
        """排队续办按原回执取已接收的分工，不使用当前焦点或重新拆分。"""
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='work_receipt_queue'").fetchone():
                return None
            row = db.execute("""SELECT o.proposal FROM work_receipt_queue q
                JOIN main_work_tasks t ON t.receipt=q.receipt
                JOIN work_dispatch_operations o ON o.receipt=q.receipt AND o.status='accepted'
                WHERE q.queue_id=? AND t.task=?""", (queue_id, task_id)).fetchone()
            if row:
                return json.loads(row[0])
        return None

    def ready(self):
        with self.store.session() as db:
            return db.execute("""SELECT q.*,t.status AS task_status,t.session_archived FROM runtime_input_queue q
                JOIN runtime_tasks t ON t.id=q.task_id WHERE q.status='queued' AND q.source='local'
                AND t.status NOT IN ('running','paused','awaiting_user')
                AND NOT EXISTS (SELECT 1 FROM runtime_input_queue p WHERE p.task_id=q.task_id
                    AND p.status='queued' AND p.id<q.id) ORDER BY q.id""").fetchall()

    def hold(self, task_id, *, db=None, expected_head=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if expected_head is not None:
                # 调度等待期间队首可能已撤回或被另一轮接收。旧失败不能搁置新队首。
                if not db.in_transaction:
                    db.execute('BEGIN IMMEDIATE')
                head = self.first(db, task_id)
                if not head or head['id'] != expected_head:
                    return
            changed = db.execute("""UPDATE runtime_input_queue SET status='draft'
                WHERE task_id=? AND status='queued' AND source='local'""", (task_id,)).rowcount
            if changed:
                self._sync_receipts(db, ('draft',), task_id=task_id)

    @staticmethod
    def verify_consumed(db, head, session_id, message_id):
        row = db.execute('SELECT status,session_id,runtime_message_id FROM runtime_input_queue WHERE id=?',
                         (head['id'],)).fetchone()
        if head['source'] == 'external':
            # 外部渠道只保存占位，accept 会释放占位，原文由渠道自己的事务接收。
            if row is None:
                return
        elif row and tuple(row) == ('accepted', session_id, message_id):
            return
        raise StateConflict('前一条要求仍在排队，未插入新的执行轮次。')

    @classmethod
    def accept(cls, db, task_id, session_id, source, request_id, runtime_message_id=None):
        head = cls.first(db, task_id)
        if not head or (head['source'], head['request_id'], head['session_id']) != (source, request_id, session_id):
            raise StateConflict('队列或目标会话已变化，请重新核对')
        if source == 'external':
            cls.release_external(db, request_id)
        else:
            db.execute("UPDATE runtime_input_queue SET status='accepted',prompt=NULL,runtime_message_id=? WHERE id=?",
                   (runtime_message_id, head['id']))
            cls._sync_receipts(db, ('accepted',), number=head['id'])

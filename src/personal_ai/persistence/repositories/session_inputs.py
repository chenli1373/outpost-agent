"""按 SQLite 接收顺序排列同一任务的输入。外部渠道仅保留引用。"""

from contextlib import nullcontext
from hashlib import sha256

from ..database import StateConflict


class SessionInputs:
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
            if 'runtime_message_id' not in columns:
                db.execute('ALTER TABLE runtime_input_queue ADD COLUMN runtime_message_id INTEGER')
            db.execute('CREATE INDEX IF NOT EXISTS runtime_input_runtime_message ON runtime_input_queue(runtime_message_id)')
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

    def enqueue(self, task_id, request_id, prompt, *, record_queue=None):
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
            number = db.execute("""INSERT INTO runtime_input_queue(task_id,session_id,source,request_id,prompt,digest)
                VALUES (?,?,'local',?,?,?)""", (task_id, session, request_id, prompt, digest)).lastrowid
            if record_queue is not None:
                record_queue(db, number)
            return {'id': number, 'status': 'queued'}

    def reserve_external(self, db, task_id, request_id):
        session = self._session(db, task_id)
        db.execute("""INSERT INTO runtime_input_queue(task_id,session_id,source,request_id)
            VALUES (?,?,'external',?) ON CONFLICT(source,request_id) DO NOTHING""", (task_id, session, request_id))

    @staticmethod
    def release_external(db, request_id):
        db.execute("DELETE FROM runtime_input_queue WHERE source='external' AND request_id=?", (request_id,))

    def has_pending(self, task_id):
        with self.store.session() as db:
            return self.first(db, task_id) is not None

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
            return row['prompt']

    def ready(self):
        with self.store.session() as db:
            return db.execute("""SELECT q.*,t.status AS task_status,t.session_archived FROM runtime_input_queue q
                JOIN runtime_tasks t ON t.id=q.task_id WHERE q.status='queued' AND q.source='local'
                AND t.status NOT IN ('running','paused','awaiting_user')
                AND NOT EXISTS (SELECT 1 FROM runtime_input_queue p WHERE p.task_id=q.task_id
                    AND p.status='queued' AND p.id<q.id) ORDER BY q.id""").fetchall()

    def hold(self, task_id, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            db.execute("""UPDATE runtime_input_queue SET status='draft'
                WHERE task_id=? AND status='queued' AND source='local'""", (task_id,))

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

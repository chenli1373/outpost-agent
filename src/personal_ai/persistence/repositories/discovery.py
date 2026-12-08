from ..database import StateConflict


class DiscoveryRecords:
    def __init__(self, store):
        self.store = store
        with store.session() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS discovery_sources (
                    project TEXT PRIMARY KEY, path TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS discovery_suggestions (
                    id INTEGER PRIMARY KEY, project TEXT NOT NULL, source TEXT NOT NULL,
                    path TEXT NOT NULL, version TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', UNIQUE(project, path, version)
                );
            ''')
            for table, columns in {
                'discovery_sources': {'template': 'TEXT'},
                'discovery_suggestions': {'template': 'TEXT', 'task_id': 'INTEGER',
                                          'model_authorized': 'INTEGER NOT NULL DEFAULT 0'},
            }.items():
                existing = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
                for name, declaration in columns.items():
                    if name not in existing:
                        db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS discovery_task ON discovery_suggestions(task_id)')

    def configure(self, project, path, template=None):
        with self.store.session() as db:
            if path is None:
                db.execute('DELETE FROM discovery_sources WHERE project=?', (project,))
            else:
                db.execute('INSERT OR REPLACE INTO discovery_sources(project,path,template) VALUES (?, ?, ?)',
                           (project, str(path), template))

    def sources(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute('SELECT * FROM discovery_sources ORDER BY project')]

    def suggest(self, project, source, path, version):
        with self.store.session() as db:
            row = db.execute('''
                INSERT INTO discovery_suggestions(project,source,path,version,template)
                SELECT project,path,?,?,template FROM discovery_sources WHERE project=? AND path=?
                AND NOT EXISTS (SELECT 1 FROM discovery_suggestions WHERE project=? AND status='pending')
                ON CONFLICT DO NOTHING RETURNING id
            ''', (str(path), version, project, source, project)).fetchone()
            return row['id'] if row else None

    def pending(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute('''
                SELECT id,project FROM discovery_suggestions WHERE status='pending' ORDER BY id
            ''')]

    def get(self, number):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM discovery_suggestions WHERE id=?', (number,)).fetchone()
            if row is None:
                raise KeyError(number)
            return dict(row)

    def decide(self, number, status):
        with self.store.session() as db:
            changed = db.execute('UPDATE discovery_suggestions SET status=? WHERE id=? AND status=?',
                                 (status, number, 'pending')).rowcount
            if not changed:
                raise StateConflict('建议已处理或不存在')

    def refresh(self, number, version):
        with self.store.session() as db:
            existing = db.execute("SELECT id FROM discovery_suggestions WHERE project=(SELECT project FROM discovery_suggestions WHERE id=?) AND path=(SELECT path FROM discovery_suggestions WHERE id=?) AND version=?",
                                  (number, number, version)).fetchone()
            db.execute("UPDATE discovery_suggestions SET status='superseded' WHERE id=? AND status='pending'", (number,))
            if existing:
                return existing['id']
            return db.execute("""INSERT INTO discovery_suggestions(project,source,path,version,template)
                SELECT project,source,path,?,template FROM discovery_suggestions WHERE id=? RETURNING id""",
                              (version, number)).fetchone()['id']

    def authorize_model(self, number):
        with self.store.session() as db:
            db.execute('UPDATE discovery_suggestions SET model_authorized=1 WHERE id=? AND task_id IS NOT NULL',
                       (number,))

    def awaiting_first_start(self, task_id):
        with self.store.session() as db:
            # The initial authorization pause is recorded before discovery acceptance.
            return db.execute("""SELECT 1 FROM runtime_tasks t JOIN runtime_events accepted ON accepted.task_id=t.id
                WHERE t.id=? AND t.status='paused' AND accepted.type='discovery_accepted'
                AND EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id
                            AND e.type='task_paused' AND e.id<accepted.id)
                AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id
                                AND e.type IN ('task_paused','task_resumed') AND e.id>accepted.id)
                LIMIT 1""", (task_id,)).fetchone() is not None

    def require_model_authorization(self, task_id):
        with self.store.session() as db:
            row = db.execute('SELECT model_authorized FROM discovery_suggestions WHERE task_id=?', (task_id,)).fetchone()
            if row and not row['model_authorized']:
                raise StateConflict('请先在建议详情中明确授权模型读取固定材料快照')

    def queued_tasks(self):
        with self.store.session() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_tasks'").fetchone():
                return []
            return [row['task_id'] for row in db.execute("""SELECT d.task_id FROM discovery_suggestions d
                JOIN runtime_tasks t ON t.id=d.task_id WHERE d.model_authorized=1 AND t.status='running'
                AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id
                                AND e.type IN ('task_started','discovery_recovery_required'))""")]

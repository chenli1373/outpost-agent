from hashlib import file_digest, sha256
from contextlib import closing, contextmanager, nullcontext
from collections import Counter
import gzip
import json
from pathlib import Path
import sqlite3

from ..artifacts.file_evidence import frozen_new_write_status
from ..domain.session import DIRECTORY_PREVIEW_PREFIX, FILE_REFERENCE_HEADER
from ..domain.skill_repair import SKILL_REPAIR_MAX_ROUNDS, failed_skill_validations


class DispatchBudgetReached(RuntimeError):
    def __init__(self, reason, stage):
        super().__init__(f'{reason}（{stage}）')
        self.reason = reason
        self.stage = stage


class StateConflict(ValueError):
    pass


OUTPUT_FORMATS = frozenset({'markdown', 'html'})


def comparable_packet(text):
    return text.replace('\r\n', '\n').strip('\n')


def holdout_material_key(text):
    """仅用于独立材料查重，保留原始快照及其摘要。"""
    value = comparable_packet(text).strip()
    return value.removesuffix('。').rstrip() or value


SKILL_OBSERVATION_BATCHES = """
CREATE TABLE IF NOT EXISTS skill_observation_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    task_type TEXT NOT NULL,
    project_key TEXT NOT NULL,
    status TEXT NOT NULL,
    observation_ids TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


SKILL_OBSERVATIONS = """
CREATE TABLE IF NOT EXISTS skill_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    task_type TEXT NOT NULL,
    project_key TEXT NOT NULL,
    ticket_id INTEGER REFERENCES tickets(id),
    runtime_task_id INTEGER,
    runtime_artifact_id INTEGER,
    evidence TEXT,
    input_digest TEXT NOT NULL,
    output_digest TEXT,
    skill_version TEXT,
    status TEXT NOT NULL,
    accepted INTEGER NOT NULL DEFAULT 0,
    feedback_digest TEXT,
    steps TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT,
    UNIQUE(scope, project_key, ticket_id),
    UNIQUE(scope, runtime_task_id)
);
"""


@contextmanager
def database_connection(path, *, readonly=False):
    target = path.as_uri() + '?mode=ro' if readonly else path
    with closing(sqlite3.connect(target, uri=readonly, timeout=2 if readonly else 5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        if readonly:
            db.execute('PRAGMA query_only=ON')
        yield db


def connection_settings(db):
    return {name: db.execute(f'PRAGMA {name}').fetchone()[0]
            for name in ('foreign_keys', 'busy_timeout', 'journal_mode', 'synchronous', 'query_only')}


def database_problem(error):
    code = getattr(error, 'sqlite_errorcode', 0) & 0xff
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return 'busy'
    if code == sqlite3.SQLITE_FULL:
        return 'full'
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return 'invalid'
    return 'missing_invalid_or_unreadable'


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.session() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tickets (
                    id INTEGER PRIMARY KEY,
                    source TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    input TEXT NOT NULL,
                    skill_version TEXT NOT NULL,
                    output_format TEXT NOT NULL DEFAULT 'markdown',
                    status TEXT NOT NULL DEFAULT 'observed',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    draft TEXT,
                    revision TEXT,
                    review TEXT,
                    edited TEXT,
                    feedback TEXT,
                    error TEXT,
                    UNIQUE(source, digest)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY,
                    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
                    status TEXT NOT NULL,
                    detail TEXT,
                    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS ticket_status ON tickets(status, id);
                CREATE TABLE IF NOT EXISTS attempt_history (
                    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
                    attempt INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    draft TEXT, revision TEXT, review TEXT, error TEXT,
                    PRIMARY KEY(ticket_id, attempt)
                );
                CREATE TABLE IF NOT EXISTS scan_notes (
                    source TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY(source, reason)
                );
                CREATE TABLE IF NOT EXISTS attempt_context (
                    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
                    attempt INTEGER NOT NULL,
                    provenance TEXT NOT NULL,
                    PRIMARY KEY(ticket_id, attempt)
                );
                CREATE TABLE IF NOT EXISTS ticket_reviews (
                    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
                    attempt INTEGER NOT NULL,
                    stage TEXT NOT NULL,
                    assessment TEXT NOT NULL,
                    PRIMARY KEY(ticket_id, attempt, stage)
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS inbox_policies (
                    source TEXT PRIMARY KEY, workflow TEXT NOT NULL,
                    model TEXT, paused INTEGER NOT NULL DEFAULT 0, epoch INTEGER NOT NULL DEFAULT 0,
                    intake_enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS automatic_usage (
                    day TEXT PRIMARY KEY, calls INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS model_calls (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, owner INTEGER NOT NULL,
                    attempt INTEGER NOT NULL, arm TEXT NOT NULL, model TEXT NOT NULL, stage TEXT,
                    stop_reason TEXT NOT NULL DEFAULT 'pending', tokens INTEGER, elapsed_seconds REAL
                );
                CREATE TABLE IF NOT EXISTS agent_tool_audit (
                    model_call_id INTEGER NOT NULL REFERENCES model_calls(id) ON DELETE CASCADE,
                    call_id TEXT NOT NULL, tool TEXT NOT NULL, status TEXT NOT NULL,
                    reason TEXT, arguments_digest TEXT, evidence TEXT, PRIMARY KEY(model_call_id,call_id)
                );
                CREATE TABLE IF NOT EXISTS conversation_decisions (
                    request_id TEXT PRIMARY KEY,
                    input_digest TEXT NOT NULL,
                    target_json TEXT NOT NULL,
                    entry TEXT NOT NULL,
                    status TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    decision_json TEXT,
                    response_json TEXT,
                    request_json TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS conversation_decision_status
                    ON conversation_decisions(status, created_at);
                CREATE INDEX IF NOT EXISTS desktop_work_acknowledgement
                    ON conversation_decisions(json_extract(response_json,'$.message_id'))
                    WHERE entry='desktop' AND status='completed' AND json_valid(response_json)
                    AND json_extract(response_json,'$.work_task.task_id') IS NOT NULL;
                CREATE TABLE IF NOT EXISTS conversation_pending_context (
                    context_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    conversation_id INTEGER,
                    kind TEXT NOT NULL,
                    candidates TEXT NOT NULL,
                    prompt_digest TEXT NOT NULL,
                    expected_revision TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active'
                );
                CREATE INDEX IF NOT EXISTS conversation_pending_active
                    ON conversation_pending_context(owner, status, expires_at);
                CREATE INDEX IF NOT EXISTS model_call_owner ON model_calls(kind, owner);
                CREATE TABLE IF NOT EXISTS dispatch_budget_additions (
                    kind TEXT NOT NULL, owner INTEGER NOT NULL, calls INTEGER NOT NULL,
                    PRIMARY KEY(kind, owner)
                );
                CREATE TABLE IF NOT EXISTS repair_runs (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL,
                    status TEXT NOT NULL, max_rounds INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, history TEXT NOT NULL DEFAULT '[]',
                    error TEXT, candidate_version TEXT, acknowledged_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS review_format_releases (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, model TEXT NOT NULL,
                    contract TEXT NOT NULL, repair_id INTEGER REFERENCES repair_runs(id),
                    evidence TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS skill_observation_policies (
                    scope TEXT PRIMARY KEY,
                    observe_enabled INTEGER NOT NULL DEFAULT 1,
                    extract_enabled INTEGER NOT NULL DEFAULT 0,
                    publish_enabled INTEGER NOT NULL DEFAULT 0,
                    extraction_epoch INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bad_case_observations (
                    id INTEGER PRIMARY KEY, trace_id TEXT, request_id TEXT, task_id INTEGER, session_id INTEGER,
                    source TEXT NOT NULL, category TEXT NOT NULL, actual_summary TEXT NOT NULL, expected_summary TEXT,
                    evidence_json TEXT NOT NULL DEFAULT '{}', dedupe_key TEXT, status TEXT NOT NULL DEFAULT 'observed',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS bad_case_observation_status ON bad_case_observations(status, id);
                CREATE TABLE IF NOT EXISTS bad_cases (
                    id INTEGER PRIMARY KEY, case_key TEXT UNIQUE NOT NULL, status TEXT NOT NULL DEFAULT 'accepted',
                    category TEXT NOT NULL, root_cause TEXT, expected_summary TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bad_case_occurrences (
                    case_id INTEGER NOT NULL REFERENCES bad_cases(id), observation_id INTEGER NOT NULL REFERENCES bad_case_observations(id),
                    PRIMARY KEY(case_id, observation_id)
                );
                CREATE TABLE IF NOT EXISTS bad_case_reviews (
                    id INTEGER PRIMARY KEY, observation_id INTEGER NOT NULL REFERENCES bad_case_observations(id),
                    suggestion_json TEXT NOT NULL DEFAULT '{}', reviewer TEXT, decision TEXT,
                    rationale TEXT, evidence_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS bad_case_review_observation ON bad_case_reviews(observation_id, id);
                CREATE TABLE IF NOT EXISTS bad_case_transitions (
                    id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES bad_cases(id),
                    from_status TEXT, to_status TEXT NOT NULL, actor TEXT NOT NULL,
                    reason TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS regression_cases (
                    id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL UNIQUE REFERENCES bad_cases(id),
                    input_fixture TEXT NOT NULL, expected_summary TEXT NOT NULL, dependency_snapshot TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'candidate', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS regression_case_runs (
                    id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES bad_cases(id),
                    lane TEXT NOT NULL, status TEXT NOT NULL, version TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS regression_case_runs_case ON regression_case_runs(case_id, id);
                CREATE TABLE IF NOT EXISTS bad_case_repairs (
                    case_id INTEGER NOT NULL REFERENCES bad_cases(id), repair_id INTEGER NOT NULL REFERENCES repair_runs(id),
                    role TEXT NOT NULL DEFAULT 'fix', created_at TEXT NOT NULL,
                    PRIMARY KEY(case_id, repair_id)
                );
                CREATE INDEX IF NOT EXISTS bad_case_repairs_case ON bad_case_repairs(case_id, repair_id);
                CREATE TABLE IF NOT EXISTS mcp_servers (
                    name TEXT PRIMARY KEY, version TEXT NOT NULL, identity TEXT NOT NULL, capabilities_json TEXT NOT NULL DEFAULT '{}',
                    webhook_token_digest TEXT, status TEXT NOT NULL DEFAULT 'active', updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_cursors (
                    server TEXT NOT NULL, account TEXT NOT NULL, cursor TEXT, updated_at TEXT NOT NULL,
                    PRIMARY KEY(server, account)
                );
                CREATE TABLE IF NOT EXISTS mcp_events (
                    id INTEGER PRIMARY KEY, server TEXT NOT NULL, account TEXT NOT NULL, event_type TEXT NOT NULL, source_id TEXT NOT NULL,
                    dedupe_key TEXT UNIQUE NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', permission_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    trace_id TEXT, status TEXT NOT NULL DEFAULT 'candidate', approved_by TEXT, failure_reason TEXT,
                    task_id INTEGER,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mcp_event_status ON mcp_events(status, id);
            """)
            from ..observability.trace_context import initialize
            initialize(db)
            mcp_event_columns = {row['name'] for row in db.execute('PRAGMA table_info(mcp_events)')}
            if 'task_id' not in mcp_event_columns:
                db.execute('ALTER TABLE mcp_events ADD COLUMN task_id INTEGER')
            mcp_server_columns = {row['name'] for row in db.execute('PRAGMA table_info(mcp_servers)')}
            if 'webhook_token_digest' not in mcp_server_columns:
                db.execute('ALTER TABLE mcp_servers ADD COLUMN webhook_token_digest TEXT')
            decision_columns = {row['name'] for row in db.execute('PRAGMA table_info(conversation_decisions)')}
            if 'request_json' not in decision_columns:
                db.execute('ALTER TABLE conversation_decisions ADD COLUMN request_json TEXT')
            policy_columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_observation_policies)')}
            if 'extraction_epoch' not in policy_columns:
                db.execute('ALTER TABLE skill_observation_policies ADD COLUMN extraction_epoch INTEGER NOT NULL DEFAULT 0')
            db.execute(SKILL_OBSERVATIONS)
            observation_columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_observations)')}
            if 'project_key' not in observation_columns:
                db.execute("ALTER TABLE skill_observations ADD COLUMN project_key TEXT NOT NULL DEFAULT ''")
            if 'runtime_task_id' not in observation_columns:
                db.execute("ALTER TABLE skill_observations ADD COLUMN runtime_task_id INTEGER")
            if 'runtime_artifact_id' not in observation_columns:
                db.execute('ALTER TABLE skill_observations ADD COLUMN runtime_artifact_id INTEGER')
            if 'evidence' not in observation_columns:
                db.execute('ALTER TABLE skill_observations ADD COLUMN evidence TEXT')
            # Retain foreign-key references to rebuilt tables.
            db.commit()
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('PRAGMA legacy_alter_table=ON')
            db.execute('BEGIN IMMEDIATE')
            if any([row['name'] for row in db.execute('SELECT name FROM pragma_index_info(?)', (idx['name'],))]
                   == ['scope', 'ticket_id'] for idx in db.execute('PRAGMA index_list(skill_observations)')):
                db.execute('ALTER TABLE skill_observations RENAME TO legacy_skill_observations')
                db.execute(SKILL_OBSERVATIONS)
                columns = ','.join(row['name'] for row in db.execute('PRAGMA table_info(skill_observations)'))
                db.execute(f'INSERT INTO skill_observations({columns}) SELECT {columns} FROM legacy_skill_observations')
                db.execute("""UPDATE sqlite_sequence SET seq=max(seq,coalesce((SELECT seq FROM sqlite_sequence
                              WHERE name='legacy_skill_observations'),0)) WHERE name='skill_observations'""")
                db.execute('DROP TABLE legacy_skill_observations')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS skill_observation_runtime_task
                          ON skill_observations(scope,runtime_task_id) WHERE runtime_task_id IS NOT NULL''')
            db.execute('''CREATE INDEX IF NOT EXISTS skill_observation_group
                          ON skill_observations(scope,project_key,task_type,status,accepted)''')
            db.execute("""CREATE TABLE IF NOT EXISTS skill_observation_archives (
                observation_id INTEGER PRIMARY KEY REFERENCES skill_observations(id) ON DELETE CASCADE,
                compressed_evidence BLOB NOT NULL
            )""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS skill_observation_archive_replaced
                AFTER UPDATE OF evidence ON skill_observations
                WHEN json_extract(new.evidence,'$.archive_digest') IS NULL
                BEGIN DELETE FROM skill_observation_archives WHERE observation_id=new.id; END""")
            db.execute(SKILL_OBSERVATION_BATCHES)
            batch_columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_observation_batches)')}
            old_unique_constraint = any(index['origin'] == 'u'
                                        for index in db.execute('PRAGMA index_list(skill_observation_batches)'))
            if old_unique_constraint or 'project_key' not in batch_columns:
                db.execute('ALTER TABLE skill_observation_batches RENAME TO legacy_observation_batches')
                db.execute(SKILL_OBSERVATION_BATCHES)
                project_column = 'project_key' if 'project_key' in batch_columns else "''"
                db.execute(f"""INSERT INTO skill_observation_batches(id,scope,task_type,project_key,status,
                               observation_ids,reason,created_at)
                    SELECT id,scope,task_type,{project_column},status,observation_ids,reason,created_at
                    FROM legacy_observation_batches""")
                db.execute('DROP TABLE legacy_observation_batches')
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS skill_observation_pending_group
                ON skill_observation_batches(scope,project_key,task_type) WHERE status='awaiting_evaluation'""")
            db.commit()
            db.execute('PRAGMA legacy_alter_table=OFF')
            db.execute('PRAGMA foreign_keys=ON')
            db.execute("""CREATE TABLE IF NOT EXISTS skill_observation_trials (
                          batch_id INTEGER PRIMARY KEY REFERENCES skill_observation_batches(id),
                          evaluation_plan TEXT NOT NULL, trial TEXT NOT NULL, observation_snapshot TEXT NOT NULL,
                          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            trial_columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_observation_trials)')}
            for name, definition in (('status', "TEXT NOT NULL DEFAULT 'queued'"), ('candidate', 'TEXT'),
                                     ('diagnostic', 'TEXT'), ('evaluation_id', 'INTEGER'), ('candidate_kind', 'TEXT'),
                                     ('repair_history', "TEXT NOT NULL DEFAULT '[]'")):
                if name not in trial_columns:
                    db.execute(f'ALTER TABLE skill_observation_trials ADD COLUMN {name} {definition}')
            if 'evidence' not in {row['name'] for row in db.execute('PRAGMA table_info(agent_tool_audit)')}:
                db.execute('ALTER TABLE agent_tool_audit ADD COLUMN evidence TEXT')
            if 'stage' not in {row['name'] for row in db.execute('PRAGMA table_info(model_calls)')}:
                db.execute('ALTER TABLE model_calls ADD COLUMN stage TEXT')
            call_columns = {row['name'] for row in db.execute('PRAGMA table_info(model_calls)')}
            for column, definition in (('budget_owner', 'INTEGER'), ('budget_bucket', 'TEXT'), ('tokens_partial', 'INTEGER NOT NULL DEFAULT 0'), ('token_usage', 'TEXT'), ('context_view', 'TEXT')):
                if column not in call_columns:
                    db.execute(f'ALTER TABLE model_calls ADD COLUMN {column} {definition}')
            db.execute('CREATE INDEX IF NOT EXISTS model_call_budget ON model_calls(kind,budget_owner,budget_bucket)')
            repair_columns = {row['name'] for row in db.execute('PRAGMA table_info(repair_runs)')}
            if 'candidate_version' not in repair_columns:
                db.execute('ALTER TABLE repair_runs ADD COLUMN candidate_version TEXT')
            if 'acknowledged_at' not in repair_columns:
                db.execute('ALTER TABLE repair_runs ADD COLUMN acknowledged_at TEXT')
            if 'trigger' not in repair_columns:
                db.execute('ALTER TABLE repair_runs ADD COLUMN trigger TEXT')
            if 'auto_queued' not in {row['name'] for row in db.execute('PRAGMA table_info(tickets)')}:
                db.execute('ALTER TABLE tickets ADD COLUMN auto_queued INTEGER NOT NULL DEFAULT 0')
                db.execute("UPDATE tickets SET auto_queued=1 WHERE status='queued' AND NOT EXISTS ("
                           "SELECT 1 FROM events WHERE ticket_id=tickets.id AND detail='Queued by user')")
            if 'output_format' not in {row['name'] for row in db.execute('PRAGMA table_info(tickets)')}:
                db.execute("ALTER TABLE tickets ADD COLUMN output_format TEXT NOT NULL DEFAULT 'markdown'")
            if 'epoch' not in {row['name'] for row in db.execute('PRAGMA table_info(inbox_policies)')}:
                db.execute('ALTER TABLE inbox_policies ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0')
            if 'intake_enabled' not in {row['name'] for row in db.execute('PRAGMA table_info(inbox_policies)')}:
                db.execute('ALTER TABLE inbox_policies ADD COLUMN intake_enabled INTEGER NOT NULL DEFAULT 1')
            if 'superseded_by' not in {row['name'] for row in db.execute('PRAGMA table_info(tickets)')}:
                db.execute('ALTER TABLE tickets ADD COLUMN superseded_by INTEGER REFERENCES tickets(id)')
            if 'review_resume' not in {row['name'] for row in db.execute('PRAGMA table_info(tickets)')}:
                db.execute('ALTER TABLE tickets ADD COLUMN review_resume TEXT')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS ticket_replacement ON tickets(superseded_by)')

    def session(self):
        return database_connection(self.path)

    def start_repair(self, kind, scope, *, max_rounds=3):
        with self.session() as db:
            return db.execute(
                'INSERT INTO repair_runs(kind,scope,status,max_rounds) VALUES (?,?,?,?)',
                (kind, str(scope), 'running', max_rounds)).lastrowid

    def handoff_runtime_repair(self, task_id, diagnosis):
        """Create an idempotent, reviewable Harness handoff for a Runtime failure."""
        trigger = {'task_id': task_id, 'category': diagnosis['category'],
                   'reason': diagnosis['reason'], 'repair_layer': diagnosis['repair_layer'],
                   'evidence': diagnosis['evidence']}
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM runtime_tasks WHERE id=?', (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            row = db.execute('''SELECT id,trigger FROM repair_runs
                                WHERE kind='runtime_harness' AND json_extract(trigger, '$.task_id')=?
                                ORDER BY id DESC LIMIT 1''', (task_id,)).fetchone()
            if row is not None:
                self.check_runtime_repair_origin(json.loads(row['trigger']), db=db)
                return row['id']
            self.check_runtime_repair_origin(trigger, db=db)
            history = json.dumps([{'attempt': 0, 'stage': 'handoff', 'diagnosis': diagnosis}],
                                 ensure_ascii=False)
            return db.execute('''INSERT INTO repair_runs(kind,scope,status,max_rounds,history,error,trigger)
                                 VALUES (?,?,?,?,?,?,?)''',
                              ('runtime_harness', f'runtime:{task_id}', 'needs_review', 3, history,
                               'harness_entry_pending', json.dumps(trigger, ensure_ascii=False))).lastrowid

    def check_runtime_repair_origin(self, trigger, *, db=None):
        attempts = trigger['evidence'].get('attempt_ids', [])
        if not attempts:
            return
        if db is None:
            with self.session() as connection:
                return self.check_runtime_repair_origin(trigger, db=connection)
        latest = db.execute('''SELECT a.id,a.status,a.reason,t.status AS task_status
                               FROM runtime_attempts a JOIN runtime_tasks t ON t.id=a.task_id
                               WHERE a.task_id=? ORDER BY a.number DESC LIMIT 1''', (trigger['task_id'],)).fetchone()
        if (latest is None or latest['id'] != attempts[-1] or latest['reason'] != trigger['reason']
                or latest['status'] != latest['task_status']
                or latest['status'] not in {'failed', 'context_limit', 'iteration_limit', 'output_limit'}):
            raise StateConflict('交接记录中的原始失败轮次已变化，请核对原任务和修复记录。')

    @staticmethod
    def _runtime_replay_context_events(db, session_id, *, before_event_id=None):
        return db.execute("""SELECT id,type FROM runtime_events WHERE session_id=?
                AND (type IN ('context_compacted', 'context_summary_started', 'pi_context_rebuilt')
                     OR (type='pi_context_compacted' AND (
                         json_extract(detail,'$.json_chars_before') IS NOT json_extract(detail,'$.json_chars')
                         OR json_extract(detail,'$.utf8_bytes_before') IS NOT json_extract(detail,'$.utf8_bytes'))))
                AND (? IS NULL OR id<?) ORDER BY id LIMIT 3""", (session_id, before_event_id, before_event_id)).fetchall()

    def check_runtime_repair_replay_turns(self, task_id, *, attempt_id=None, db=None):
        """Return follow-ups with optional directories, pause flag and original revocation event ID."""
        with (self.session() if db is None else nullcontext(db)) as db:
            session = db.execute("SELECT id,attempt_id FROM runtime_sessions WHERE task_id=? AND role='executor' "
                                 'AND (? IS NULL OR attempt_id=?) ORDER BY attempt DESC,id DESC LIMIT 1',
                                 (task_id, attempt_id, attempt_id)).fetchone()
            if session is None:
                return ()
            session_id = session['id']
            context_events = self._runtime_replay_context_events(db, session_id)
            if context_events:
                blockers = '、'.join(f'事件 {event_id}（{event_type}）' for event_id, event_type in context_events)
                raise StateConflict(f'当前 CLI 复验无法还原原任务的上下文处理记录：{blockers}。')
            users = db.execute("""SELECT id,content,name,input_text,created_at FROM runtime_messages
                                  WHERE session_id=? AND role='user' ORDER BY id""", (session_id,)).fetchall()
            single_turn = len(users) < 2
            if single_turn and db.execute("""SELECT 1 FROM runtime_tool_calls WHERE session_id=?
                    AND tool IN ('write','edit') AND status NOT IN ('proposed','denied') LIMIT 1""",
                    (session_id,)).fetchone() is None:
                return ()
            reason = '原任务包含多轮输入或输出续写，需逐轮回放才能验证原故障'
            reads = self.runtime_repair_original_reads(db, task_id, session['attempt_id'])
            writes = self.runtime_replay_writes(db, task_id, session['attempt_id'])
            valid_writes = set()
            by_path = {}
            for write in writes:
                if write['status'] in {'new_file', 'edit'}:
                    by_path.setdefault(write['path'], []).append(write)
            for path, chain in by_path.items():
                chain.sort(key=lambda write: write['input_turn'])
                if any(next_write['status'] != 'edit' or next_write['before_sha256'] != previous['sha256']
                       or next_write['input_turn'] == previous['input_turn']
                       or next_write['finished_at'] <= previous['finished_at']
                       for previous, next_write in zip(chain, chain[1:])):
                    continue
                for read in reads:
                    if read['path'] != path:
                        continue
                    previous = next((write for write in reversed(chain) if write['input_turn'] < read['input_turn']), None)
                    if previous and previous['finished_at'] >= read['created_at']:
                        break
                    same_turn = next((write for write in chain if write['input_turn'] == read['input_turn']), None)
                    if same_turn is not None:
                        if not self.replay_mutation_read_matches(read, same_turn):
                            break
                        continue
                    digest = previous['sha256'] if previous else chain[0].get('before_sha256')
                    if digest != read['sha256']:
                        break
                else:
                    valid_writes.update(write['id'] for write in chain)
            if single_turn:
                for write in writes:
                    if len(users) != 1 or write['id'] not in valid_writes or write['input_turn'] != 1:
                        tool = db.execute('SELECT tool FROM runtime_tool_calls WHERE id=?', (write['id'],)).fetchone()[0]
                        raise StateConflict(f'单轮复验需要隔离原写入路径，当前无法复验工具记录 '
                                            f'{write["id"]}（{tool}）。')
                unsupported = db.execute("""SELECT c.id,c.tool FROM runtime_tool_calls c
                    LEFT JOIN runtime_read_evidence r ON r.tool_record_id=c.id
                    WHERE c.session_id=? AND c.tool NOT IN ('write','edit')
                    AND (c.tool!='read' OR c.status!='ok' OR r.tool_record_id IS NULL)
                    ORDER BY c.id LIMIT 1""", (session_id,)).fetchone()
                if unsupported:
                    raise StateConflict(f'单轮隔离文件复验不支持工具记录 {unsupported["id"]}（{unsupported["tool"]}）。')
                return ()
            input_events = {'user_message', 'output_continuation_requested'}
            events = db.execute("""SELECT id,type,detail FROM runtime_events WHERE session_id=?
                                  AND (type IN ('user_message', 'output_continuation_requested', 'session_finished',
                                                'task_started', 'task_paused', 'task_resumed', 'task_recovered')
                                       OR type LIKE 'permission_%') ORDER BY id""", (session_id,)).fetchall()
            first_start = next((i for i, row in enumerate(events) if row['type'] == 'task_started'), len(events))
            replay_caps = {'document.read'} | {f"artifact.{write['tool']}" for write in writes
                                              if write['id'] in valid_writes}
            represented_events = set()
            user_positions = [i for i, event in enumerate(events) if event['type'] in input_events]
            boundaries = [row for row in events if row['type'] in input_events or row['type'] == 'session_finished']
            if len(boundaries) != 2 * len(users):
                raise StateConflict(reason)
            followups = []
            for index, user in enumerate(users):
                entry, finish = boundaries[2 * index:2 * index + 2]
                if finish['type'] != 'session_finished':
                    raise StateConflict(reason)
                detail = json.loads(entry['detail'])
                if user['name'] == 'output_continuation' and index > 0:
                    previous_finish = boundaries[2 * index - 1]
                    source = detail.get('source_call_id')
                    if (entry['type'] != 'output_continuation_requested' or user['input_text'] != '继续'
                            or json.loads(previous_finish['detail']).get('status') != 'output_limit'
                            or not self._has_replay_continuation(db, session_id, users, index, source, previous_finish['id'])):
                        raise StateConflict(reason)
                    followups.append((None, source))
                    continue
                if (user['name'] is not None or entry['type'] != 'user_message'
                        or bool(detail.get('followup')) != (index > 0) or detail.get('chars') != len(user['content'])
                        or (index > 0 and json.loads(boundaries[2 * index - 1]['detail']).get('status') != 'completed')):
                    raise StateConflict(reason)
                if index == 0:
                    continue
                position = user_positions[index]
                controls = events[position + 1:position + 4]
                paused = ([row['type'] for row in controls] == ['task_paused', 'task_resumed', 'task_started']
                          and json.loads(controls[0]['detail']).get('status') == 'paused'
                          and json.loads(controls[1]['detail']).get('status') == 'running')
                if paused:
                    represented_events.update((position + 1, position + 2))
                directories = ()
                if user['input_text'] is not None:
                    prefix = user['input_text'] + FILE_REFERENCE_HEADER + '\n'
                    if not user['content'].startswith(prefix):
                        raise StateConflict(reason)
                    paths = {row['path'] for row in reads if row['input_turn'] == index + 1}
                    directories = self._replay_reference_directories(user['content'][len(prefix):],
                                                                    detail.get('reference_entries'), paths, reason)
                    permission_index = position - 1
                    if permission_index < first_start or events[permission_index]['type'] != 'permission_authorized':
                        raise StateConflict(reason)
                    permission = json.loads(events[permission_index]['detail'])
                    reference_grant = permission.get('capabilities')
                    if (not permission.get('skill_scripts') and ('document.read' in (reference_grant or ())
                            and set(reference_grant) <= replay_caps)):
                        represented_events.add(permission_index)
                revocation = None
                previous = events[position - 1]
                if (index == len(users) - 1 and user['input_text'] is None
                        and previous['type'] == 'permission_revoked'
                        and events[position - 2]['id'] == boundaries[2 * index - 1]['id']
                        and not any(row['input_turn'] >= index + 1 for row in reads)):
                    permission = json.loads(previous['detail'])
                    if (set(permission.get('capabilities', ())) <= replay_caps
                            and permission.get('capabilities') and not permission.get('skill_scripts')
                            and not any(item['input_turn'] > index for item in writes)):
                        represented_events.add(position - 1)
                        revocation = previous['id']
                followup = (user['content'], user['input_text'])
                if directories or paused or revocation is not None:
                    followup += (directories,)
                if paused or revocation is not None:
                    followup += (paused,)
                if revocation is not None:
                    followup += (revocation,)
                followups.append(followup)
            lifecycle = [row for index, row in enumerate(events) if index >= first_start
                         and index not in represented_events
                         and row['type'] not in input_events | {'session_finished', 'task_started'}]
            tools = db.execute("""SELECT c.id,c.tool FROM runtime_tool_calls c
                LEFT JOIN runtime_read_evidence r ON r.tool_record_id=c.id
                WHERE c.session_id=? AND (c.tool!='read' OR c.status!='ok' OR r.tool_record_id IS NULL)
                ORDER BY c.id""", (session_id,)).fetchall()
            tools = [tool for tool in tools if tool['id'] not in valid_writes]
            if lifecycle or tools:
                blockers = [f"事件 {row['id']}（{row['type']}）" for row in lifecycle[:3]]
                for tool in tools[:3]:
                    blocker = f"工具记录 {tool['id']}（{tool['tool']}）"
                    if tool['tool'] in {'write', 'edit'}:
                        evidence = self.runtime_replay_write_evidence(db, session_id, tool['id'])
                        blocker += {'new_file': '，新建产物快照已核对，仍需隔离输出环境',
                                    'edit': '，编辑快照已核对，仍需无冲突的逐轮证据',
                                    'overwrite': '，覆盖需要可验证的写入前状态'}.get(evidence['status'], '，原写入证据不足')
                        blocker += f"（输入轮次 {evidence['input_turn']}）"
                        if evidence['status'] == 'new_file':
                            dependent = [read for read in reads if read['path'] == evidence['path']]
                            mismatched = [read['id'] for read in dependent if (
                                read['input_turn'] < evidence['input_turn']
                                or read['created_at'] <= evidence['finished_at']
                                or read['sha256'] != evidence['sha256'])]
                            if mismatched:
                                blocker += f"，产物读取记录 {', '.join(map(str, mismatched))} 与原写入证据冲突"
                            elif dependent:
                                blocker += f"，后续产物读取记录 {', '.join(str(read['id']) for read in dependent)}"
                    blockers.append(blocker)
                raise StateConflict(f'{reason}。当前逐轮复验暂不支持以下记录：{"、".join(blockers)}。')
            if db.execute("""SELECT 1 FROM runtime_tasks t WHERE t.id=? AND
                (t.mode!='interactive' OR t.previous_task_id IS NOT NULL
                 OR EXISTS (SELECT 1 FROM runtime_messages WHERE session_id=? AND role='system' AND id>?)
                 OR EXISTS (SELECT 1 FROM runtime_model_calls c WHERE c.session_id=?
                            AND c.model_selection IS NOT t.model_selection))""",
                (task_id, session_id, users[0]['id'], session_id)).fetchone():
                raise StateConflict(reason)
            return tuple(followups)

    @staticmethod
    def runtime_replay_write_status(db, session_id, tool_id):
        return Store.runtime_replay_write_evidence(db, session_id, tool_id)['status']

    @staticmethod
    def runtime_replay_writes(db, task_id, attempt_id):
        return [{'id': row['id'], **Store.runtime_replay_write_evidence(db, row['session_id'], row['id'])}
                for row in db.execute('''SELECT c.id,c.session_id FROM runtime_tool_calls c
                    JOIN runtime_sessions s ON s.id=c.session_id AND s.task_id=c.task_id
                    WHERE c.task_id=? AND s.attempt_id=? AND s.role='executor' AND c.tool IN ('write','edit')
                    ORDER BY c.id''', (task_id, attempt_id))]

    @staticmethod
    def runtime_replay_write_evidence(db, session_id, tool_id):
        row = db.execute("""SELECT t.tool,t.status,t.side_effect,c.status AS model_status,p.preview,
                f.path,f.content,f.sha256,a.id AS artifact_id,t.created_at,t.finished_at,b.original AS edit_before, 1 + (
                    SELECT COUNT(*) FROM runtime_events e WHERE e.session_id=t.session_id
                        AND e.type='session_finished' AND e.created_at<t.created_at
                ) AS input_turn
            FROM runtime_tool_calls t
            LEFT JOIN runtime_model_calls c ON c.id=t.model_call_id AND c.session_id=t.session_id AND c.task_id=t.task_id
            LEFT JOIN runtime_edit_previews p ON p.tool_record_id=t.id
            LEFT JOIN runtime_artifacts initial ON initial.id=CASE WHEN json_valid(p.preview)
                    THEN json_extract(p.preview,'$.snapshot_artifact_id') END
                AND initial.session_id=t.session_id AND initial.task_id=t.task_id
                AND initial.kind='runtime_edit_snapshot' AND initial.content_ref='runtime-edit-snapshot://' || t.id
            LEFT JOIN runtime_edit_snapshots b ON b.artifact_id=initial.id
            LEFT JOIN runtime_file_snapshots f ON f.tool_record_id=t.id
            LEFT JOIN runtime_artifacts a ON a.id=f.artifact_id AND a.session_id=t.session_id
                AND a.task_id=t.task_id AND a.kind='runtime_file'
            WHERE t.id=? AND t.session_id=?""", (tool_id, session_id)).fetchone()
        evidence = {'status': 'incomplete', 'input_turn': row['input_turn'] if row else None}
        if (row is None or row['status'] != 'ok' or row['side_effect'] != 'filesystem'
                or row['model_status'] != 'completed' or not row['preview'] or row['artifact_id'] is None):
            return evidence
        before = row['edit_before'] if row['tool'] == 'edit' else None
        status = frozen_new_write_status(row['path'], row['content'], row['sha256'], row['preview'], edit_before=before)
        if status not in {'new_file', 'edit'}:
            evidence['status'] = status
        elif {'new_file': 'write', 'edit': 'edit'}[status] == row['tool'] and row['finished_at'] is not None:
            evidence.update(status=status, tool=row['tool'], path=row['path'], sha256=row['sha256'],
                            artifact_id=row['artifact_id'], created_at=row['created_at'], finished_at=row['finished_at'])
            if status == 'edit':
                evidence.update(before_sha256=sha256(before).hexdigest(), before=before)
        return evidence

    @staticmethod
    def runtime_repair_initial_directories(db, task_id, attempt_id):
        """Get the directory previews that were part of the original first input."""
        original = db.execute('''SELECT m.content,m.input_text,e.detail FROM runtime_sessions s
            JOIN runtime_messages m ON m.id=(SELECT MIN(id) FROM runtime_messages WHERE session_id=s.id AND role='user')
            JOIN runtime_events e ON e.id=(SELECT MIN(id) FROM runtime_events WHERE session_id=s.id AND type='user_message')
            WHERE s.task_id=? AND s.attempt_id=? AND s.role='executor' ''', (task_id, attempt_id)).fetchone()
        if original is None:
            return ()
        entries = json.loads(original['detail']).get('reference_entries')
        if entries is not None:
            return tuple((path, preview) for path, preview in entries if preview is not None)
        if original['input_text'] is None:
            return ()
        prefix = original['input_text'] + FILE_REFERENCE_HEADER + '\n'
        if not original['content'].startswith(prefix):
            return ()
        suffix = original['content'][len(prefix):]
        if DIRECTORY_PREVIEW_PREFIX not in suffix:
            return ()
        return Store._replay_reference_directories(suffix, None, (), '首轮目录引用缺少可核对的原始预览',
                                                   require_file_reads=False)

    @staticmethod
    def _replay_reference_directories(suffix, entries, read_paths, reason, *, require_file_reads=True):
        if entries is None:
            # Older events have only the rendered prompt. Verify the preview verbatim at replay time.
            entries = []
            for line in suffix.split('\n'):
                if line.startswith('- '):
                    entries.append((line[2:], None))
                elif line.startswith(DIRECTORY_PREVIEW_PREFIX) and entries and entries[-1][1] is None:
                    entries[-1] = (entries[-1][0], line)
                else:
                    raise StateConflict(reason)
            entries = [(path, '' if preview is None and path not in read_paths and any(
                Path(path) in Path(read).parents for read in read_paths) else preview) for path, preview in entries]
        lines = []
        directories = []
        for path, preview in entries:
            lines.append(f'- {path}')
            if preview is None:
                if require_file_reads and path not in read_paths:
                    raise StateConflict(reason)
                continue
            if not Path(path).is_absolute() or (preview and not preview.startswith(DIRECTORY_PREVIEW_PREFIX)):
                raise StateConflict(reason)
            directories.append((path, preview))
            if preview:
                lines.append(preview)
        if '\n'.join(lines) != suffix:
            raise StateConflict(reason)
        return tuple(directories)

    @staticmethod
    def _has_replay_continuation(db, session_id, users, index, source_id, finish_id):
        previous, current = users[index - 1:index + 1]
        next_time = users[index + 1]['created_at'] if index + 1 < len(users) else None
        return db.execute('''SELECT 1 FROM runtime_output_continuations o
            JOIN runtime_model_calls source ON source.id=o.source_call_id AND source.session_id=o.session_id
            JOIN runtime_model_calls target ON target.id=o.target_call_id AND target.session_id=o.session_id
            JOIN runtime_events e ON e.session_id=o.session_id AND e.type='partial_response_saved'
                AND json_extract(e.detail,'$.model_call_id')=source.id
            JOIN runtime_messages m ON m.id=json_extract(e.detail,'$.message_id') AND m.session_id=o.session_id
            LEFT JOIN runtime_output_continuations prior ON prior.target_call_id=source.id
            WHERE o.session_id=:session AND o.source_call_id=:source AND e.id<:finish
                AND source.status='completed' AND source.stop_reason='length' AND source.started_at>=:previous_time
                AND source.id=(SELECT MAX(id) FROM runtime_model_calls WHERE session_id=:session AND started_at<:current_time)
                AND target.started_at>=:current_time AND (:next_time IS NULL OR target.started_at<:next_time)
                AND m.role='assistant' AND m.name='output_limit_reply' AND m.id>:previous AND m.id<:current
                AND m.content!='' AND o.prefix=COALESCE(prior.prefix,'') || m.content''',
            {'session': session_id, 'source': source_id, 'finish': finish_id,
             'previous': previous['id'], 'previous_time': previous['created_at'],
             'current': current['id'], 'current_time': current['created_at'], 'next_time': next_time}).fetchone() is not None

    @staticmethod
    def active_multiturn_replay(db, task_id):
        return db.execute("""SELECT 1 FROM repair_runs WHERE scope=? AND kind='runtime_harness'
            AND status='cli_replay_running' AND json_extract(history,'$[#-1].expected_turns')>1""",
            (f'runtime:{task_id}',)).fetchone() is not None

    @staticmethod
    def runtime_repair_original_reads(db, task_id, attempt_id):
        return db.execute('''SELECT c.id,r.path,r.sha256,c.created_at,c.finished_at, 1 + (
                SELECT COUNT(*) FROM runtime_events e WHERE e.session_id=c.session_id
                    AND e.type='session_finished' AND e.created_at<c.created_at
            ) AS input_turn FROM runtime_read_evidence r
            JOIN runtime_tool_calls c ON c.id=r.tool_record_id
            JOIN runtime_sessions s ON s.id=c.session_id
            WHERE c.task_id=? AND s.attempt_id=? AND s.role='executor' ORDER BY c.id''',
            (task_id, attempt_id)).fetchall()

    @staticmethod
    def replay_mutation_read_matches(read, mutation):
        if mutation['status'] not in {'new_file', 'edit'} or not read['finished_at']:
            return False
        if read['finished_at'] < mutation['created_at']:
            return mutation['status'] == 'edit' and read['sha256'] == mutation['before_sha256']
        return mutation['finished_at'] < read['created_at'] and read['sha256'] == mutation['sha256']

    @staticmethod
    def runtime_replay_round_files(db, task_id, session_id):
        replay = db.execute("""SELECT json_extract(r.trigger,'$.evidence.attempt_ids[#-1]') AS origin,
            1 + (SELECT COUNT(*) FROM runtime_events e WHERE e.session_id=s.id
                 AND e.type='session_finished') AS input_turn
            FROM runtime_sessions s JOIN repair_runs r ON r.scope=? AND r.kind='runtime_harness'
                AND r.status='cli_replay_running'
                AND (json_extract(r.history,'$[#-1].round_read_scope')=1
                     OR json_extract(r.history,'$[#-1].reference_followups')=1)
                AND json_extract(r.history,'$[#-1].replay_attempt_id')=s.attempt_id
            WHERE s.id=? AND s.task_id=?""", (f'runtime:{task_id}', session_id, task_id)).fetchone()
        if replay is None:
            return None
        reads = Store.runtime_repair_original_reads(db, task_id, replay['origin'])
        writes = Store.runtime_replay_writes(db, task_id, replay['origin'])
        if any(write['status'] not in {'new_file', 'edit'} for write in writes):
            raise StateConflict('复验写入证据已变化')
        turn = replay['input_turn']
        digests = {}
        for row in reads:
            if row['input_turn'] == turn:
                digests.setdefault(Path(row['path']), set()).add(row['sha256'])
        current_writes = {Path(write['path']): write['sha256'] for write in writes
                          if write['input_turn'] == turn and write['status'] == 'new_file'}
        edits = {Path(write['path']): write for write in writes
                 if write['input_turn'] == turn and write['status'] == 'edit'}
        output_sources = {Path(write['path']): write for write in sorted(writes, key=lambda row: row['input_turn'])
                          if write['input_turn'] < turn}
        required = output_sources.keys() & (digests.keys() | edits.keys())
        carried = {}
        if required:
            for row in db.execute('''SELECT f.path,f.content,t.id,t.session_id FROM runtime_file_snapshots f
                JOIN runtime_tool_calls t ON t.id=f.tool_record_id
                WHERE t.task_id=? AND t.session_id=?''', (task_id, session_id)):
                path = Path(row['path'])
                if path in required:
                    actual = Store.runtime_replay_write_evidence(db, row['session_id'], row['id'])
                    expected = output_sources[path]
                    keys = ('status', 'input_turn', 'path', 'sha256', 'before_sha256')
                    if all(actual.get(key) == expected.get(key) for key in keys):
                        carried[path] = row['content']
            if required != carried.keys():
                raise StateConflict('逐轮复验缺少前轮生成的隔离产物')
        upcoming = {}
        for write in sorted(writes, key=lambda row: row['input_turn']):
            path = Path(write['path'])
            if write['input_turn'] >= turn and path in digests and path not in output_sources:
                upcoming.setdefault(path, write)
        for path, write in upcoming.items():
            if write['status'] == 'edit' and (path in edits or digests[path] == {write['before_sha256']}):
                carried[path] = write['before']
        current_edits = {path: (carried.get(path, write['before']), write['before_sha256'], write['sha256'])
                         for path, write in edits.items()}
        return digests, current_writes, carried, current_edits

    @staticmethod
    def check_runtime_repair_read_budget(db, task_id, required, *, call_cap, proposal_cap):
        if not required:
            return
        task = db.execute('''SELECT tool_calls,tool_call_limit,tool_proposals,tool_proposal_limit
                                FROM runtime_tasks WHERE id=?''', (task_id,)).fetchone()
        for label, used, saved_cap, service_cap in (
            ('工具调用', task['tool_calls'], task['tool_call_limit'], call_cap),
            ('工具提议', task['tool_proposals'], task['tool_proposal_limit'], proposal_cap),
        ):
            limit = min((cap for cap in (saved_cap, service_cap) if cap is not None), default=None)
            if limit is not None and (remaining := max(0, limit - used)) < required:
                raise StateConflict(f'原任务复验的{label}额度不足，重读原材料至少需要 {required} 次，剩余 {remaining} 次')

    def claim_runtime_repair(self, repair_id):
        with self.session() as db:
            row = db.execute("""UPDATE repair_runs
                SET status='running',error=NULL,acknowledged_at=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE id=? AND kind='runtime_harness' AND attempts=0
                  AND ((status='needs_review' AND error='harness_entry_pending')
                       OR (status='interrupted' AND error='service_stopped'))
                RETURNING id""", (repair_id,)).fetchone()
            if row is None:
                if not db.execute('SELECT 1 FROM repair_runs WHERE id=?', (repair_id,)).fetchone():
                    raise KeyError(repair_id)
                raise StateConflict('该 Harness 记录已经生成候选或正在生成，不允许清零重跑')
            return row['id']

    def reserve_runtime_repair_round(self, repair_id):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT attempts,max_rounds,history FROM repair_runs
                WHERE id=? AND kind='runtime_harness' AND status='running'""", (repair_id,)).fetchone()
            if row is None or row['attempts'] >= row['max_rounds']:
                raise StateConflict('Harness 计划生成轮次已用尽或状态已变化')
            attempt = row['attempts'] + 1
            history = json.loads(row['history'])
            if attempt == 1:
                history.append({'stage': 'proposal', 'history': []})
            history[-1]['history'].append({'attempt': attempt, 'status': 'running'})
            db.execute('UPDATE repair_runs SET attempts=?,history=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',
                       (attempt, json.dumps(history, ensure_ascii=False), repair_id))
            return attempt

    def finish_runtime_repair_round(self, repair_id, attempt, record):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT attempts,history,trigger FROM repair_runs
                WHERE id=? AND kind='runtime_harness' AND status='running'""", (repair_id,)).fetchone()
            if row is None or row['attempts'] != attempt:
                raise StateConflict('Harness 计划生成轮次已变化')
            if record['status'] == 'proposed':
                self.check_runtime_repair_origin(json.loads(row['trigger']), db=db)
            history = json.loads(row['history'])
            history[-1]['history'][-1] = {'attempt': attempt, **record}
            db.execute('UPDATE repair_runs SET history=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',
                       (json.dumps(history, ensure_ascii=False), repair_id))
            if record['status'] == 'proposed':
                self.finish_repair(repair_id, 'needs_review', db=db)

    def transition_runtime_repair(self, repair_id, status, record, *, db=None):
        if db is None:
            with self.session() as connection:
                connection.execute('BEGIN IMMEDIATE')
                return self.transition_runtime_repair(repair_id, status, record, db=connection)
        row = db.execute("SELECT kind,status,history,trigger FROM repair_runs WHERE id=?", (repair_id,)).fetchone()
        if row is None:
            raise KeyError(repair_id)
        if row['kind'] != 'runtime_harness':
            raise StateConflict('该修复记录不是 Runtime Harness 交接')
        transitions = {
            'needs_review': {'applied'},
            'applied': {'cli_replay_running', 'rolled_back'},
            'cli_replay_running': {'cli_replay_failed', 'cli_replay_passed'},
            'cli_replay_failed': {'rolled_back'},
            'cli_replay_passed': {'rolled_back'},
        }
        if status not in transitions.get(row['status'], set()):
            raise StateConflict(f'Harness 修复记录不能从 {row["status"]} 变更为 {status}')
        if status == 'applied':
            trigger = json.loads(row['trigger'])
            self.check_runtime_repair_origin(trigger, db=db)
            self.check_runtime_repair_replay_turns(trigger['task_id'], db=db)
        history = json.loads(row['history'])
        history.append(record)
        db.execute('''UPDATE repair_runs SET status=?,error=NULL,history=?,updated_at=CURRENT_TIMESTAMP
                      WHERE id=?''', (status, json.dumps(history, ensure_ascii=False), repair_id))

    def claim_review_format_repair(self):
        with self.session() as db:
            pending = db.execute("SELECT id FROM repair_runs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not pending:
                return None
            row = db.execute('''UPDATE repair_runs SET status='running',updated_at=CURRENT_TIMESTAMP
                                WHERE id=? AND status='queued' RETURNING id,scope,trigger''', pending).fetchone()
            return dict(row) | {'trigger': json.loads(row['trigger'])} if row else None

    def repair_origin_is_current(self, ticket_id, attempt):
        with self.session() as db:
            return db.execute('''SELECT 1 FROM tickets WHERE id=? AND attempts=?
                                 AND status='failed' AND superseded_by IS NULL''', (ticket_id, attempt)).fetchone() is not None

    def record_repair_attempt(self, repair_id, record, *, db=None, count_attempt=True):
        if db is None:
            with self.session() as connection:
                return self.record_repair_attempt(repair_id, record, db=connection, count_attempt=count_attempt)
        row = db.execute('SELECT kind,attempts,history FROM repair_runs WHERE id=?', (repair_id,)).fetchone()
        if row is None:
            raise KeyError(repair_id)
        history = json.loads(row['history'])
        history.append(record)
        db.execute('''UPDATE repair_runs SET attempts=?,history=?,updated_at=CURRENT_TIMESTAMP
                      WHERE id=?''', (row['attempts'] if row['kind'] == 'runtime_harness' else row['attempts'] + int(count_attempt),
                       json.dumps(history, ensure_ascii=False), repair_id))

    def runtime_replay_delivery_artifacts(self, finish, *, db=None):
        artifact_ids = finish.get('replay_artifact_ids')
        if not artifact_ids:
            return {}
        if db is None:
            with self.session() as connection:
                return self.runtime_replay_delivery_artifacts(finish, db=connection)
        rows = db.execute("""SELECT a.id,a.version FROM json_each(?) ids
            JOIN runtime_artifacts a ON a.id=ids.value
            JOIN runtime_sessions s ON s.id=a.session_id AND s.task_id=a.task_id
            WHERE a.task_id=? AND s.attempt_id=? AND a.kind!='runtime_edit_snapshot'
            ORDER BY ids.key""", (json.dumps(artifact_ids), finish.get('replay_task_id'),
                                    finish.get('replay_attempt_id')))
        return {row['id']: row['version'] for row in rows}

    def record_runtime_replay_output_review(self, repair_id, attempt_id, artifact_id, verdict, note):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            repair = db.execute('SELECT kind,history FROM repair_runs WHERE id=?', (repair_id,)).fetchone()
            if repair is None:
                raise KeyError(repair_id)
            history = json.loads(repair['history'])
            finish = next((entry for entry in reversed(history) if entry.get('stage') == 'cli_replay_finished'), {})
            if (repair['kind'] != 'runtime_harness' or finish.get('replay_attempt_id') != attempt_id
                    or artifact_id not in finish.get('replay_artifact_ids', ())):
                raise StateConflict('产物不属于该修复记录中已结束的复验轮次')
            artifacts = self.runtime_replay_delivery_artifacts(finish, db=db)
            if artifact_id not in artifacts:
                raise StateConflict('该记录不是可进行业务验收的复验产物')
            review = {'stage': 'cli_replay_output_review', 'replay_attempt_id': attempt_id,
                      'artifact_id': artifact_id, 'artifact_version': artifacts[artifact_id],
                      'verdict': verdict, 'note': note, 'source': 'manual'}
            previous = next((entry for entry in reversed(history) if entry.get('stage') == review['stage']
                             and entry.get('artifact_id') == artifact_id), None)
            if previous != review:
                self.record_repair_attempt(repair_id, review, db=db)
            return review

    def finish_repair(self, repair_id, status, *, error=None, candidate_version=None, db=None):
        if db is None:
            with self.session() as connection:
                return self.finish_repair(repair_id, status, error=error,
                                          candidate_version=candidate_version, db=connection)
        if not db.execute('''UPDATE repair_runs SET status=?,error=?,candidate_version=?,updated_at=CURRENT_TIMESTAMP
                             WHERE id=? AND status='running' ''',
                          (status, error, candidate_version, repair_id)).rowcount:
            raise StateConflict(f'Repair run {repair_id} is no longer running')

    def get_repair(self, repair_id):
        with self.session() as db:
            row = db.execute('SELECT * FROM repair_runs WHERE id=?', (repair_id,)).fetchone()
            if row is None:
                raise KeyError(repair_id)
            result = dict(row)
            result['history'] = json.loads(result['history'])
            if result['trigger'] is not None:
                result['trigger'] = json.loads(result['trigger'])
            result['usage'] = self.usage(db, 'repair', repair_id, reveal=True)
            return result

    def review_format_release(self, scope, model, *, db=None):
        if db is None:
            with self.session() as connection:
                return self.review_format_release(scope, model, db=connection)
        row = db.execute('''SELECT * FROM review_format_releases WHERE scope=? AND model=?
                            ORDER BY id DESC LIMIT 1''', (str(scope), model)).fetchone()
        return dict(row) | {'evidence': json.loads(row['evidence'])} if row else None

    def release_review_format(self, scope, model, contract, repair_id, evidence, trigger=None, *, db=None):
        if db is None:
            with self.session() as connection:
                return self.release_review_format(scope, model, contract, repair_id, evidence,
                                                  trigger=trigger, db=connection)
        db.execute('''INSERT INTO review_format_releases(scope,model,contract,repair_id,evidence)
                      VALUES (?,?,?,?,?)''', (str(scope), model, contract, repair_id, json.dumps(evidence)))
        if repair_id is not None:
            db.execute('''UPDATE repair_runs SET acknowledged_at=COALESCE(acknowledged_at,CURRENT_TIMESTAMP)
                          WHERE id=?''', (repair_id,))
        if trigger is not None and trigger['model'] == model:
            self.queue_repaired_review(db, scope, repair_id, trigger)

    def queue_repaired_review(self, db, scope, repair_id, trigger):
        ticket_id, attempt, stage = (trigger[key] for key in ('ticket_id', 'attempt', 'stage'))
        row = db.execute('''SELECT t.*, c.provenance FROM tickets t JOIN attempt_context c
                            ON c.ticket_id=t.id AND c.attempt=t.attempts
                            WHERE t.id=? AND t.attempts=? AND t.status='failed' AND t.superseded_by IS NULL''',
                         (ticket_id, attempt)).fetchone()
        if (row is None or not self.source_in(row['source'], scope)
                or row['revision' if stage == 'Re-review' else 'draft'] is None):
            return
        policy = db.execute('SELECT epoch,paused FROM inbox_policies WHERE source=? AND model=?',
                            (str(scope), trigger['model'])).fetchone()
        if policy is None or policy['epoch'] != trigger['epoch'] or policy['paused']:
            return
        provenance = json.loads(row['provenance'])['stages'][stage]
        provenance.pop('review_format_repair_id', None)
        # 批准的格式修复会改变提示词；旧摘要只用于审计，不作为修复后续跑的上下文。
        provenance.pop('prompt_sha256', None)
        recovery = {'stage': stage, 'provenance': provenance, 'repair_id': repair_id,
                    'epoch': trigger['epoch'], 'model': trigger['model'],
                    'model_environment': trigger.get('model_environment')}
        db.execute('INSERT INTO attempt_history VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                   (ticket_id, attempt, row['status'], row['draft'], row['revision'], row['review'], row['error']))
        db.execute("UPDATE tickets SET status='queued',auto_queued=1,review_resume=? WHERE id=?",
                   (json.dumps(recovery), ticket_id))
        self.log(db, ticket_id, 'queued', f'已批准修复 {repair_id}，恢复 {stage}')

    def review_format_verifications(self, scope, repair_id, *, db=None):
        if db is None:
            with self.session() as connection:
                return self.review_format_verifications(scope, repair_id, db=connection)
        rows = db.execute('''SELECT id,history FROM repair_runs
            WHERE kind='harness_review_format_verification' AND scope=? AND status='completed'
            AND json_extract(history, '$[0].source_repair_id')=? ORDER BY id''', (str(scope), repair_id))
        return [(row['id'], json.loads(row['history'])[0]) for row in rows]

    def list_repairs(self, *, runtime_task_id=None):
        scope = f'runtime:{runtime_task_id}' if runtime_task_id is not None else None
        with self.session() as db:
            return [dict(row) for row in db.execute('''SELECT id,kind,scope,status,attempts,max_rounds,error,
                                                             candidate_version,acknowledged_at
                                                      FROM repair_runs
                                                      WHERE (? IS NULL OR (kind='runtime_harness' AND scope=?))
                                                      ORDER BY id DESC''', (scope, scope))]

    def pending_repair_reviews(self):
        with self.session() as db:
            return [dict(row) for row in db.execute('''SELECT id,kind,scope,error,trigger,
                CASE WHEN kind='runtime_harness' THEN (
                    SELECT json_object('verdict',json_extract(value,'$.verdict'),
                                       'error',json_extract(value,'$.error'),
                                       'isolation_mode',json_extract(value,'$.isolation_mode'),
                                       'baseline_status',json_extract(value,'$.baseline.verdict'),
                                       'baseline_error',json_extract(value,'$.baseline.error'),
                                       'same_executed_cases',value -> '$.same_executed_cases',
                                       'test_digests',json_extract(value,'$.test_digests'),
                                       'fixed_test_passed',value -> '$.fixed_test_passed')
                    FROM json_each(repair_runs.history)
                    WHERE json_extract(value,'$.stage')='isolated_replay'
                    ORDER BY key DESC LIMIT 1
                ) END AS latest_replay,
                CASE WHEN kind='runtime_harness' THEN (
                    SELECT CASE
                        WHEN json_extract(value,'$.history[#-1].candidate.change_kind')='not_repairable' THEN 'not_repairable'
                        WHEN json_extract(value,'$.history[#-1].candidate.target') IS NULL THEN 'plan_only'
                    END
                    FROM json_each(repair_runs.history)
                    WHERE json_extract(value,'$.stage')='proposal'
                      AND json_type(value,'$.history[#-1].candidate')='object'
                    ORDER BY key DESC LIMIT 1
                ) END AS candidate_notice FROM repair_runs
                WHERE status='needs_review' AND acknowledged_at IS NULL ORDER BY id''')]

    def acknowledge_repair(self, repair_id):
        with self.session() as db:
            if not db.execute('''UPDATE repair_runs SET acknowledged_at=COALESCE(acknowledged_at,CURRENT_TIMESTAMP)
                                 WHERE id=? AND status='needs_review' ''', (repair_id,)).rowcount:
                if not db.execute('SELECT 1 FROM repair_runs WHERE id=?', (repair_id,)).fetchone():
                    raise KeyError(repair_id)
                raise StateConflict('只有待人工复核的修复记录可以标为已阅')

    @staticmethod
    def log(db, ticket_id, status, detail=None):
        db.execute("INSERT INTO events(ticket_id,status,detail) VALUES (?,?,?)", (ticket_id, status, detail))

    @staticmethod
    def source_in(source, inbox):
        return Path(source).is_relative_to(Path(inbox))

    def ingest(self, source, digest, text, skill_version, *, auto_model=None, inbox=None,
               output_format='markdown'):
        if output_format not in OUTPUT_FORMATS:
            raise ValueError(f'Unsupported output format: {output_format}')
        inbox = Path(inbox) if inbox is not None else Path(source).parent
        with self.session() as db:
            policy = db.execute('SELECT model,paused,intake_enabled FROM inbox_policies WHERE source=?',
                                (str(inbox),)).fetchone()
            status = 'queued' if auto_model and policy and policy['model'] == auto_model and policy['intake_enabled'] and not policy['paused'] else 'observed'
            row = db.execute("""INSERT INTO tickets(source,digest,input,skill_version,output_format,status,auto_queued)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(source,digest) DO NOTHING RETURNING id""",
                (source, digest, text, skill_version, output_format, status, status == 'queued')).fetchone()
            if row:
                self.log(db, row[0], status)
                return row[0]
            return None

    def note_skip(self, source, reason):
        with self.session() as db:
            db.execute("INSERT OR IGNORE INTO scan_notes VALUES (?,?)", (source, reason))

    def scan_notes(self, inbox=None):
        with self.session() as db:
            return [dict(row) for row in db.execute('SELECT * FROM scan_notes ORDER BY source, reason')
                    if inbox is None or self.source_in(row['source'], inbox)]

    def configure_inbox(self, inbox, workflow):
        with self.session() as db:
            registered = db.execute('SELECT workflow FROM inbox_policies WHERE source=?', (str(inbox),)).fetchone()
            if registered and registered[0] != workflow:
                raise StateConflict('An inbox cannot be reassigned to a different workflow')
            if not registered and workflow == 'weekly' and any(
                    self.source_in(row[0], inbox) for row in db.execute('SELECT DISTINCT source FROM tickets')):
                raise StateConflict('The previous research inbox cannot be reassigned to weekly reports')
            legacy = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('auto_source','auto_model')"))
            if legacy.get('auto_source') == str(inbox):
                if workflow != 'research':
                    raise StateConflict('The previous research inbox cannot be reassigned to weekly reports')
                db.execute("DELETE FROM settings WHERE key IN ('auto_source','auto_model')")
                db.execute('INSERT OR IGNORE INTO inbox_policies(source,workflow,model,paused) VALUES (?,?,?,1)',
                           (str(inbox), workflow, legacy.get('auto_model')))
                self.return_queued_to_observation(db, inbox, 'Automatic intake requires a daily limit', automatic_only=True)
            db.execute('INSERT OR IGNORE INTO inbox_policies(source,workflow) VALUES (?,?)', (str(inbox), workflow))

    def set_auto(self, source, enabled, model_id='test', *, daily_limit=None, automatic_intake=True):
        with self.session() as db:
            if daily_limit is not None:
                db.execute("INSERT OR REPLACE INTO settings VALUES ('auto_daily_limit',?)", (str(daily_limit),))
            previous = db.execute('SELECT model,intake_enabled FROM inbox_policies WHERE source=?', (str(source),)).fetchone()
            model = model_id if enabled else None
            intake = bool(enabled and automatic_intake)
            db.execute('''INSERT INTO inbox_policies(source,workflow,model,intake_enabled) VALUES (?,'research',?,?)
                          ON CONFLICT(source) DO UPDATE SET epoch=epoch+((model IS NOT excluded.model)
                              OR (model IS NOT NULL AND intake_enabled<>excluded.intake_enabled)),
                          model=excluded.model,intake_enabled=excluded.intake_enabled,paused=0''', (str(source), model, intake))
            if previous and previous['model'] is not None and previous['model'] != model:
                self.return_queued_to_observation(db, source, 'Inbox authorization withdrawn', automatic_only=False)
            elif previous and previous['intake_enabled'] and not intake:
                self.return_queued_to_observation(db, source, 'Automatic intake disabled', automatic_only=True)

    @classmethod
    def return_queued_to_observation(cls, db, source, detail, *, automatic_only):
        rows = db.execute("SELECT id,source FROM tickets WHERE status='queued' AND (?=0 OR auto_queued=1)",
                          (automatic_only,)).fetchall()
        for row in rows:
            if cls.source_in(row['source'], source):
                status, = db.execute("""UPDATE tickets SET status=CASE WHEN review_resume IS NULL THEN 'observed' ELSE 'failed' END,
                                       auto_queued=0,review_resume=NULL WHERE id=? RETURNING status""", (row['id'],)).fetchone()
                cls.log(db, row['id'], status, detail)

    def pause(self, source):
        with self.session() as db:
            db.execute('UPDATE inbox_policies SET paused=1 WHERE source=?', (str(source),))
            self.return_queued_to_observation(db, source, 'Automatic intake paused', automatic_only=True)
            db.execute('''UPDATE repair_runs SET status='failed', error='review_format_intake_paused',
                          updated_at=CURRENT_TIMESTAMP WHERE scope=? AND kind='harness_review_format'
                          AND status='queued' ''', (str(source),))

    def is_paused(self, source):
        with self.session() as db:
            return bool(db.execute('SELECT paused FROM inbox_policies WHERE source=?', (str(source),)).fetchone()[0])

    @staticmethod
    def daily_budget(db):
        day = db.execute("SELECT date('now','localtime')").fetchone()[0]
        limit = db.execute("SELECT value FROM settings WHERE key='auto_daily_limit'").fetchone()
        used = db.execute('SELECT calls FROM automatic_usage WHERE day=?', (day,)).fetchone()
        return {'day': day, 'limit': int(limit[0]) if limit else None, 'used': used[0] if used else 0}

    def set_automatic_daily_limit(self, limit):
        """只设置共享总上限；保留用量与所有任务、来源的授权。"""
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT OR REPLACE INTO settings VALUES ('auto_daily_limit',?)", (str(limit),))
            return self.daily_budget(db)

    def automatic_usage(self):
        with self.session() as db:
            return self.daily_budget(db)

    def reserve_automatic_call(self):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._reserve_automatic_call(db)

    def _reserve_automatic_call(self, db):
        budget = self.daily_budget(db)
        if budget['limit'] is None or budget['used'] >= budget['limit']:
            return False
        db.execute('''INSERT INTO automatic_usage(day,calls) VALUES (?,1)
                      ON CONFLICT(day) DO UPDATE SET calls=calls+1''', (budget['day'],))
        return True

    def auto_enabled(self, source, model_id='test'):
        return self.authorization_epoch(source, model_id) is not None

    def intake_enabled(self, source, model_id='test'):
        with self.session() as db:
            row = db.execute('SELECT intake_enabled FROM inbox_policies WHERE source=? AND model=?',
                             (str(source), model_id)).fetchone()
            return bool(row is not None and row['intake_enabled'])

    def authorization_epoch(self, source, model_id, *, db=None):
        if db is None:
            with self.session() as db:
                return self.authorization_epoch(source, model_id, db=db)
        row = db.execute('SELECT epoch FROM inbox_policies WHERE source=? AND model=?',
                         (str(source), model_id)).fetchone()
        return row['epoch'] if row is not None else None

    @staticmethod
    def _observation_policy_key(scope, project_digest):
        return json.dumps([str(scope), project_digest]) if project_digest else str(scope)

    def skill_observation_policy(self, scope, *, project_digest=None):
        key = self._observation_policy_key(scope, project_digest)
        with self.session() as db:
            db.execute('INSERT OR IGNORE INTO skill_observation_policies(scope) VALUES (?)', (key,))
            row = db.execute('''SELECT scope,observe_enabled,extract_enabled,publish_enabled,updated_at,extraction_epoch
                                FROM skill_observation_policies WHERE scope=?''', (key,)).fetchone()
        return dict(row) | {'scope': str(scope)}

    def set_skill_observation_policy(self, scope, *, project_digest=None, observe_enabled=None,
                                     extract_enabled=None, publish_enabled=None):
        key = self._observation_policy_key(scope, project_digest)
        with self.session() as db:
            db.execute('INSERT OR IGNORE INTO skill_observation_policies(scope) VALUES (?)', (key,))
            db.execute("""UPDATE skill_observation_policies SET observe_enabled=COALESCE(?,observe_enabled),
                          extract_enabled=COALESCE(?,extract_enabled),publish_enabled=COALESCE(?,publish_enabled),
                          extraction_epoch=extraction_epoch + (COALESCE(?,observe_enabled)<>observe_enabled
                              OR COALESCE(?,extract_enabled)<>extract_enabled),
                          updated_at=CURRENT_TIMESTAMP WHERE scope=?""",
                       (observe_enabled, extract_enabled, publish_enabled, observe_enabled, extract_enabled, key))
        return self.skill_observation_policy(scope, project_digest=project_digest)

    def observation_enabled(self, db, scope, project_digest=None):
        key = self._observation_policy_key(scope, project_digest)
        policy = db.execute('SELECT observe_enabled FROM skill_observation_policies WHERE scope=?', (key,)).fetchone()
        return policy is None or bool(policy['observe_enabled'])

    @staticmethod
    def next_observation_id(db):
        return db.execute("""SELECT 1+max(coalesce((SELECT seq FROM sqlite_sequence WHERE name='skill_observations'),0),
            coalesce((SELECT max(id) FROM skill_observations),0),
            coalesce((SELECT max(ids.value) FROM skill_observation_batches b JOIN json_each(b.observation_ids) ids),0))""").fetchone()[0]

    def _record_skill_observation(self, db, *, scope, task_type, ticket_id, input_digest,
                                  output_digest, skill_version, status, accepted, feedback_digest, steps, evidence,
                                  project_digest=''):
        scope = str(scope)
        if not self.observation_enabled(db, scope, project_digest):
            return
        db.execute("""INSERT INTO skill_observations(
            id,scope,task_type,project_key,ticket_id,input_digest,output_digest,skill_version,status,
            accepted,feedback_digest,steps,evidence,expires_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now','+90 days'))
            ON CONFLICT(scope,project_key,ticket_id) DO UPDATE SET output_digest=excluded.output_digest,
            skill_version=excluded.skill_version,status=excluded.status,accepted=excluded.accepted,
            feedback_digest=excluded.feedback_digest,steps=excluded.steps,evidence=excluded.evidence,
            expires_at=excluded.expires_at""",
                   (self.next_observation_id(db), scope, task_type, project_digest, ticket_id, input_digest, output_digest, skill_version,
                    status, int(accepted), feedback_digest, json.dumps(steps), json.dumps(evidence)))
        self.refresh_observation_batch(db, scope, task_type, project_digest)

    def _observe_ticket(self, db, ticket, scope, task_type, project_digest=''):
        original = ticket['revision'] or ticket['draft']
        output = ticket['edited'] if ticket['edited'] is not None else original
        evidence = {'input_structure': 'packet', 'output_format': ticket['output_format'],
                    'input_comparison_digest': sha256(comparable_packet(ticket['input']).encode()).hexdigest(),
                    'review_verdict': json.loads(ticket['review'])['verdict'] if ticket['review'] else None,
                    'model_calls': [dict(row) for row in db.execute('''SELECT id,stage,stop_reason,elapsed_seconds
                        FROM model_calls WHERE kind='ticket' AND owner=? ORDER BY id''', (ticket['id'],))]}
        steps = []
        if ticket['draft'] is not None:
            steps.append('execution')
        if ticket['review'] is not None:
            steps.append('review')
        if ticket['revision'] is not None:
            steps.append('revision')
            if ticket['review'] is not None:
                stage = db.execute("""SELECT stage FROM ticket_reviews
                    WHERE ticket_id=? AND attempt=? AND assessment=?
                    ORDER BY (stage='Re-review') DESC LIMIT 1""",
                    (ticket['id'], ticket['attempts'], ticket['review'])).fetchone()
                # Older tickets only stored the latest review on the ticket itself.
                if stage is None or stage['stage'] == 'Re-review':
                    steps.append('re_review')
        if original is not None and output != original:
            before, after = Counter(original.splitlines()), Counter(output.splitlines())
            evidence['edit_summary'] = {
                'original_digest': sha256(original.encode()).hexdigest(),
                'lines_added': sum((after - before).values()),
                'lines_removed': sum((before - after).values()),
            }
        self._record_skill_observation(
            db, scope=scope, task_type=task_type, ticket_id=ticket['id'], input_digest=ticket['digest'],
            output_digest=sha256(output.encode()).hexdigest() if output is not None else None,
            skill_version=ticket['skill_version'], status='completed' if ticket['status'] in ('ready', 'accepted') else ticket['status'],
            accepted=ticket['status'] == 'accepted',
            feedback_digest=sha256(ticket['feedback'].encode()).hexdigest() if ticket['feedback'] else None,
            steps=steps,
            evidence=evidence, project_digest=project_digest,
        )

    def import_ticket_observations(self, scope, task_type, ticket_ids, *, project_digest=''):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.observation_enabled(db, scope, project_digest):
                raise StateConflict('该项目已关闭 Skill 观察')
            for ticket_id in dict.fromkeys(ticket_ids):
                row = db.execute('SELECT * FROM tickets WHERE id=?', (ticket_id,)).fetchone()
                if row is None or not Path(row['source']).is_relative_to(scope):
                    raise KeyError(ticket_id)
                if (row['status'] != 'accepted' or not row['review'] or
                        json.loads(row['review'])['verdict'] != 'pass'):
                    raise StateConflict('只能纳入已有明确接受且通过独立审查的历史工单')
                exists = db.execute('SELECT 1 FROM skill_observations WHERE scope=? AND project_key=? AND ticket_id=?',
                                    (str(scope), project_digest, ticket_id)).fetchone()
                if not exists:
                    self._observe_ticket(db, row, scope, task_type, project_digest)

    @staticmethod
    def observation_skill_chain(db, version):
        if version is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_versions'").fetchone():
            return [version]
        ancestors = db.execute("""WITH RECURSIVE chain(id) AS (
            VALUES (?)
            UNION
            SELECT v.parent FROM chain JOIN skill_versions v ON v.id=chain.id
            LEFT JOIN skill_observation_trials t ON t.batch_id=json_extract(v.evidence,'$.observation_batch')
            WHERE v.parent IS NOT NULL AND v.published_by_evaluation IS NOT NULL AND NOT v.rejected
              AND COALESCE(t.candidate_kind, json_extract(t.evaluation_plan,'$.change_kind'), 'revision')<>'new'
        ) SELECT id FROM chain""", (version,))
        return [row['id'] for row in ancestors]

    @staticmethod
    def _observation_input_key(db, row):
        if 'evidence' not in row.keys():
            return row.get('input_comparison_digest', row['input_digest'])
        metadata = json.loads(row['evidence']) if row['evidence'] else {}
        if 'input_comparison_digest' in metadata:
            return metadata['input_comparison_digest']
        # Legacy observations retain the original snapshot and derive the comparison key from its source.
        if row['ticket_id'] is not None:
            text, = db.execute('SELECT input FROM tickets WHERE id=?', (row['ticket_id'],)).fetchone()
        else:
            text, = db.execute("""SELECT m.content FROM runtime_messages m
                JOIN runtime_sessions s ON s.id=m.session_id
                WHERE s.task_id=? AND m.role='user' ORDER BY m.id LIMIT 1""", (row['runtime_task_id'],)).fetchone()
        return sha256(comparable_packet(text).encode()).hexdigest()

    def _require_distinct_observation_inputs(self, db, observations):
        if len({self._observation_input_key(db, row) for row in observations}) != len(observations):
            raise StateConflict('冻结批次包含重复输入，请使用独立材料重新分批')

    def _observation_batch_history(self, db, batch_key):
        history = db.execute("""SELECT f.status,f.observation_snapshot FROM skill_observation_batches b
            JOIN skill_observation_trials f ON f.batch_id=b.id
            WHERE b.scope=? AND b.project_key=? AND b.task_type=? ORDER BY b.id DESC""", batch_key)
        previous_inputs = set()
        for prior in history:
            if prior['status'] in ('queued', 'running', 'candidate_ready', 'evaluating', 'interrupted'):
                return True, previous_inputs
            previous_inputs.update(self._observation_input_key(db, row)
                                   for row in json.loads(prior['observation_snapshot']))
        return False, previous_inputs

    def _observation_groups(self, db, scope, task_type, project_digest):
        """Use identical grouping and input deduplication for progress and promotion."""
        eligibility = self._observation_eligibility(project_digest, db=db)
        rows = db.execute(f"""SELECT o.id,o.ticket_id,o.runtime_task_id,o.input_digest,o.accepted,o.skill_version,o.steps,o.evidence
            FROM skill_observations o
            WHERE o.scope=? AND o.project_key=? AND o.task_type=? AND {eligibility}
            ORDER BY o.accepted DESC,o.id DESC""", (scope, project_digest, task_type))
        shapes = {}
        input_keys = {}
        for row in rows:
            shape = json.loads(row['evidence']) if row['evidence'] else {}
            core_steps = tuple(step for step in json.loads(row['steps']) if step in ('execution', 'review'))
            key = (shape.get('input_structure', 'packet'), shape.get('output_format', 'markdown'),
                   core_steps or ('execution', 'review'))
            shapes.setdefault(key, {}).setdefault(row['skill_version'], []).append(row)
            input_keys[row['id']] = self._observation_input_key(db, row)
        for versions in shapes.values():
            for head in versions:
                lineage = self.observation_skill_chain(db, head)
                matches = sorted((row for version in lineage for row in versions.get(version, ())),
                                 key=lambda row: (row['accepted'], row['id']), reverse=True)
                inputs = {}
                for row in matches:
                    inputs.setdefault(input_keys[row['id']], row)
                yield inputs, len(matches) - len(inputs)

    def refresh_observation_batch(self, db, scope, task_type, project_digest=''):
        batch_key = (scope, project_digest, task_type)
        active, previous_inputs = self._observation_batch_history(db, batch_key)
        if active:
            return
        evidence = []
        for inputs, _ in self._observation_groups(db, scope, task_type, project_digest):
            if (len(inputs) >= 3 and sum(row['accepted'] for row in inputs.values()) >= 2
                    and set(inputs) - previous_inputs):
                rank = (max(row['id'] for row in inputs.values()), len(inputs))
                if not evidence or rank > (max(row['id'] for row in evidence), len(evidence)):
                    evidence = list(inputs.values())
        if not evidence:
            db.execute("""DELETE FROM skill_observation_batches WHERE scope=? AND project_key=?
                          AND task_type=? AND status='awaiting_evaluation'""", batch_key)
            return
        evidence_ids = json.dumps(sorted(row['id'] for row in evidence))
        reason = '同一项目和任务类型下，输入结构、产物格式、关键阶段及 Skill 版本链匹配，有 3 个独立输入和至少 2 个明确接受'
        pending = db.execute("""UPDATE skill_observation_batches SET observation_ids=?,reason=?
                               WHERE scope=? AND project_key=? AND task_type=? AND status='awaiting_evaluation'""",
                             (evidence_ids, reason, *batch_key))
        if not pending.rowcount:
            db.execute("""INSERT INTO skill_observation_batches(scope,project_key,task_type,status,observation_ids,reason)
                          VALUES (?,?,?,'awaiting_evaluation',?,?)""",
                       (*batch_key, evidence_ids, reason))

    def observation_counts(self, scope, project_digest):
        with self.session() as db:
            db.execute('BEGIN')
            policy = db.execute('SELECT observe_enabled,extract_enabled,publish_enabled FROM skill_observation_policies WHERE scope=?',
                                (self._observation_policy_key(scope, project_digest),)).fetchone()
            observe, extract, publish = policy or (1, 0, 0)
            counts = dict(db.execute("""SELECT count(*) AS total,
                count(*) FILTER (WHERE accepted=1 AND status='completed') AS accepted
                FROM skill_observations WHERE scope=? AND project_key=? AND expires_at>datetime('now')""",
                (str(scope), project_digest)).fetchone())
            if counts['total']:
                tasks = db.execute("""SELECT DISTINCT task_type FROM skill_observations
                    WHERE scope=? AND project_key=? AND expires_at>datetime('now')""", (str(scope), project_digest))
                groups = ((len(items), sum(row['accepted'] for row in items.values()), repeats)
                          for (task,) in tasks for items, repeats in
                          self._observation_groups(db, str(scope), task, project_digest))
                unique, accepted, repeats = max(groups, default=(0, 0, 0),
                    key=lambda g: (min(g[0], 3) + min(g[1], 2), g[1], g[0]))
                counts['closest'] = dict(unique=unique, accepted=accepted, repeats=repeats)
                counts['unreviewed'] = db.execute("""SELECT count(*) FROM skill_observations
                    WHERE scope=? AND project_key=? AND expires_at>datetime('now') AND status='unreviewed'""",
                    (str(scope), project_digest)).fetchone()[0]
            return dict(counts, observe=bool(observe), extract=bool(extract), publish=bool(publish))

    def skill_observations(self, scope, *, task_type=None, project_digest=None, ticket_id=None):
        with self.session() as db:
            query = '''SELECT * FROM skill_observations WHERE scope=? AND project_key=? AND expires_at>datetime('now')'''
            params = [str(scope), project_digest or '']
            if task_type is not None:
                query += ' AND task_type=?'
                params.append(task_type)
            if ticket_id is not None:
                query += ' AND ticket_id=?'
                params.append(ticket_id)
            query += ' ORDER BY id DESC'
            return [dict(row) for row in db.execute(query, params)]

    @staticmethod
    def _observation_eligibility(project_digest, *, db):
        source = """EXISTS (SELECT 1 FROM tickets t WHERE t.id=o.ticket_id
            AND t.skill_version=o.skill_version AND t.status IN ('ready','accepted')
            AND json_extract(t.review,'$.verdict')='pass')"""
        if project_digest and db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone():
            source = f"""({source} OR EXISTS (SELECT 1 FROM runtime_tasks t WHERE t.id=o.runtime_task_id
                AND t.status='completed'))"""
        return f"o.status='completed' AND o.expires_at>datetime('now') AND {source}"

    def skill_observation_batches(self, scope, *, task_type=None, project_digest=None):
        with self.session() as db:
            query = 'SELECT * FROM skill_observation_batches WHERE scope=?'
            params = [str(scope)]
            if project_digest is not None:
                query += ' AND project_key=?'
                params.append(project_digest)
            if task_type is not None:
                query += ' AND task_type=?'
                params.append(task_type)
            result = []
            for row in db.execute(query + ' ORDER BY id DESC', params):
                item = dict(row)
                if item['status'] == 'awaiting_evaluation':
                    eligibility = self._observation_eligibility(item['project_key'], db=db)
                    evidence = db.execute(f"""SELECT o.* FROM skill_observations o JOIN json_each(?) ids ON ids.value=o.id WHERE {eligibility}""",
                                          (item['observation_ids'],)).fetchall()
                    accepted = [record for record in evidence if record['accepted']]
                    if (len(evidence) < 3 or len(accepted) < 2
                            or len({self._observation_input_key(db, record) for record in evidence}) != len(evidence)):
                        continue
                    item['observation_ids'] = sorted(record['id'] for record in evidence)
                    item['accepted_count'] = len(accepted)
                    versions = {record['skill_version'] for record in evidence}
                    item['baseline_version'] = next(version for version in versions
                                                    if versions <= set(self.observation_skill_chain(db, version)))
                    item['regression_suggestions'] = {
                        'regression_ticket_ids': [record['ticket_id'] for record in accepted if record['ticket_id'] is not None][:9],
                        'regression_observation_ids': [record['id'] for record in accepted if record['ticket_id'] is None][:9],
                    }
                else:
                    item['observation_ids'] = json.loads(item['observation_ids'])
                trial = db.execute("""SELECT status,diagnostic,evaluation_id,candidate_kind,repair_history,
                    CASE WHEN json_extract(evaluation_plan,'$.correction_digest') IS NOT NULL
                    THEN observation_snapshot END AS correction_snapshot
                    FROM skill_observation_trials WHERE batch_id=?""", (item['id'],)).fetchone()
                if trial:
                    details = dict(trial)
                    details['repair_history'] = json.loads(details['repair_history'])
                    correction = details.pop('correction_snapshot')
                    if correction is not None:
                        details['correction_ticket_ids'] = [record['ticket_id'] for record in json.loads(correction)
                                                            if record.get('ticket_id') is not None]
                    item['trial'] = details
                result.append(item)
            return result

    def freeze_observation_trial(self, scope, batch_id, project_digest, observation_ids, plan, trial,
                                 *, extraction_epoch=None, validate_freeze=None, expected_evidence=None):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            batch = db.execute('SELECT * FROM skill_observation_batches WHERE id=? AND scope=? AND project_key=?',
                               (batch_id, str(scope), project_digest)).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            if batch['status'] != 'awaiting_evaluation':
                raise StateConflict('该批次已经冻结评测清单或不再等待确认')
            if not self.observation_enabled(db, scope, project_digest):
                raise StateConflict('该项目已关闭 Skill 观察')
            policy = db.execute('SELECT extract_enabled,extraction_epoch FROM skill_observation_policies WHERE scope=?',
                                (self._observation_policy_key(scope, project_digest),)).fetchone()
            if policy is None or not policy['extract_enabled']:
                raise StateConflict('该项目未开启 Skill 提炼')
            if extraction_epoch is not None and policy['extraction_epoch'] != extraction_epoch:
                raise StateConflict('冻结期间 Skill 观察或提炼策略已变化')
            eligibility = self._observation_eligibility(project_digest, db=db)
            rows = [dict(row) for row in db.execute(f"""SELECT o.* FROM skill_observations o
                JOIN json_each(?) ids ON ids.value=o.id WHERE {eligibility} ORDER BY o.id""",
                                                     (batch['observation_ids'],))]
            inputs = {self._observation_input_key(db, row) for row in rows}
            if ([row['id'] for row in rows] != observation_ids or len(rows) < 3 or len(inputs) != len(rows)
                    or sum(row['accepted'] for row in rows) < 2):
                raise StateConflict('该批次的观察证据已变化，请重新查看批次')
            active, previous_inputs = self._observation_batch_history(db, (str(scope), project_digest, batch['task_type']))
            if active:
                raise StateConflict('该项目已有待处理提案')
            if not inputs - previous_inputs:
                raise StateConflict('该批次没有新增的独立材料')
            lineage = self.observation_skill_chain(db, plan['baseline_version'])
            if any(row['skill_version'] not in lineage for row in rows):
                raise StateConflict('观察证据与当前生效 Skill 不在同一版本链')
            if plan.get('regression_artifacts'):
                self._require_runtime_regression_artifacts(db, plan['regression_artifacts'])
            if expected_evidence is not None and rows != expected_evidence:
                raise StateConflict('该批次的观察证据已变化，请重新查看批次')
            if 'regression_ticket_ids' in trial:
                self._require_regression_tickets(db, scope, json.dumps(trial['regression_ticket_ids']), plan)
            if validate_freeze is not None:
                validate_freeze(db)
            db.execute('INSERT INTO skill_observation_trials(batch_id,evaluation_plan,trial,observation_snapshot) VALUES (?,?,?,?)',
                       (batch_id, json.dumps(plan, ensure_ascii=False), json.dumps(trial, ensure_ascii=False),
                        json.dumps(rows, ensure_ascii=False)))
            db.execute("UPDATE skill_observation_batches SET status='trial_frozen' WHERE id=?", (batch_id,))
        return {'batch_id': batch_id, 'status': 'trial_frozen', 'plan': plan}

    def freeze_correction_trial(self, scope, task_type, ticket_ids, explicit_change, plan, trial,
                                *, extraction_epoch=None, validate_freeze=None):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            policy = db.execute('SELECT observe_enabled,extract_enabled,extraction_epoch FROM skill_observation_policies WHERE scope=?',
                                (str(scope),)).fetchone()
            if policy is None or not (policy['observe_enabled'] and policy['extract_enabled']):
                raise StateConflict('该来源未开启观察与提炼')
            if extraction_epoch is not None and policy['extraction_epoch'] != extraction_epoch:
                raise StateConflict('冻结期间 Skill 观察或提炼策略已变化')
            pending = db.execute("""SELECT 1 FROM skill_observation_batches b JOIN skill_observation_trials f ON f.batch_id=b.id
                WHERE b.scope=? AND b.project_key='' AND b.task_type=?
                AND f.status IN ('queued','running','candidate_ready','evaluating','interrupted')""",
                                 (str(scope), task_type)).fetchone()
            if pending:
                raise StateConflict('该来源已有待处理提案')
            tickets = []
            for ticket_id in dict.fromkeys(ticket_ids):
                row = db.execute('SELECT * FROM tickets WHERE id=?', (ticket_id,)).fetchone()
                if row is None or not Path(row['source']).is_relative_to(scope):
                    raise KeyError(ticket_id)
                if row['status'] not in ('accepted', 'returned') or not row['feedback']:
                    raise StateConflict('纠正证据需要来自有明确反馈的工单')
                tickets.append(row)
            material_keys = [sha256(comparable_packet(row['input']).encode()).hexdigest() for row in tickets]
            if len(set(material_keys)) != len(material_keys):
                raise StateConflict('纠正证据包含重复输入，请使用独立材料')
            if explicit_change is None:
                reasons = {' '.join(row['feedback'].casefold().split()) for row in tickets}
                if len(tickets) < 2 or len(reasons) != 1:
                    raise StateConflict('至少两份独立工单须有同一纠正，或提供明确流程变更')
            evidence_keys = sorted((key, sha256(row['feedback'].encode()).hexdigest())
                                   for key, row in zip(material_keys, tickets))
            signature = sha256(json.dumps([explicit_change, evidence_keys], ensure_ascii=False).encode()).hexdigest()
            for prior in db.execute("""SELECT json_extract(f.evaluation_plan,'$.correction_digest') AS digest,
                       f.observation_snapshot FROM skill_observation_trials f JOIN skill_observation_batches b ON b.id=f.batch_id
                WHERE b.scope=? AND b.project_key='' AND json_extract(f.evaluation_plan,'$.correction_digest') IS NOT NULL
                AND json_extract(f.trial,'$.explicit_change') IS ?""", (str(scope), explicit_change)):
                if prior['digest'] == signature:
                    raise StateConflict('这批纠正证据已经处理过')
                snapshot = json.loads(prior['observation_snapshot'])
                if (len(snapshot) == len(evidence_keys) and all(item.get('feedback_digest') for item in snapshot)
                        and sorted((self._observation_input_key(db, item), item['feedback_digest'])
                                   for item in snapshot) == evidence_keys):
                    raise StateConflict('这批纠正证据已经处理过')
            if 'regression_ticket_ids' in trial:
                self._require_regression_tickets(db, scope, json.dumps(trial['regression_ticket_ids']), plan)
            if validate_freeze is not None:
                validate_freeze(db)
            snapshot = []
            for row in tickets:
                self._observe_ticket(db, row, scope, task_type)
                observed = db.execute("SELECT * FROM skill_observations WHERE scope=? AND project_key='' AND ticket_id=?",
                                      (str(scope), row['id'])).fetchone()
                snapshot.append(dict(observed))
            db.execute("""DELETE FROM skill_observation_batches WHERE scope=? AND project_key=''
                          AND task_type=? AND status='awaiting_evaluation'""", (str(scope), task_type))
            batch_id = db.execute("""INSERT INTO skill_observation_batches(scope,project_key,task_type,status,
                observation_ids,reason) VALUES (?,'',?,'trial_frozen',?,?)""",
                                  (str(scope), task_type, json.dumps([item['id'] for item in snapshot]),
                                   '明确流程变更' if explicit_change else '独立工单中的重复纠正')).lastrowid
            plan = plan | {'correction_digest': signature}
            db.execute('INSERT INTO skill_observation_trials(batch_id,evaluation_plan,trial,observation_snapshot) VALUES (?,?,?,?)',
                       (batch_id, json.dumps(plan, ensure_ascii=False),
                        json.dumps(trial | {'explicit_change': explicit_change}, ensure_ascii=False),
                        json.dumps(snapshot, ensure_ascii=False)))
        return {'batch_id': batch_id, 'status': 'trial_frozen', 'plan': plan}

    def claim_observation_trial(self, model, scopes):
        scopes = {str(scope) for scope in scopes}
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            usage = self.daily_budget(db)
            if usage['limit'] is None or usage['used'] >= usage['limit']:
                return None
            rows = db.execute("""SELECT b.id,b.scope,b.task_type,b.project_key,f.evaluation_plan,f.observation_snapshot,f.repair_history,
                       p.epoch, json_extract(f.trial,'$.explicit_change') AS explicit_change,
                       1 + max(coalesce(json_extract(f.repair_history,'$[#-1].attempt'),0),
                               coalesce((SELECT max(attempt) FROM model_calls
                                 WHERE kind='observation_extraction' AND owner=b.id),0)) AS next_attempt
                       FROM skill_observation_batches b JOIN skill_observation_trials f ON f.batch_id=b.id
                       JOIN inbox_policies p ON p.source=b.scope AND p.model=? AND NOT p.paused
                       WHERE f.status='queued'
                       AND json_extract(f.evaluation_plan,'$.model')=? ORDER BY b.id""", (model, model))
            row = None
            for pending in rows:
                if pending['scope'] not in scopes:
                    continue
                key = self._observation_policy_key(pending['scope'], pending['project_key'])
                policy = db.execute('''SELECT extraction_epoch FROM skill_observation_policies
                                       WHERE scope=? AND observe_enabled AND extract_enabled''', (key,)).fetchone()
                if policy is not None:
                    row = pending
                    break
            if row is None:
                return None
            db.execute("UPDATE skill_observation_trials SET status='running' WHERE batch_id=?", (row['id'],))
            return dict(row) | {'extraction_epoch': policy['extraction_epoch'],
                                'evaluation_plan': json.loads(row['evaluation_plan']),
                                'observation_snapshot': json.loads(row['observation_snapshot']),
                                'repair_history': json.loads(row['repair_history'])}

    def decide_observation_trial(self, scope, batch_id, project_digest, decision):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT b.task_type,t.status,t.evaluation_id,t.repair_history,e.status AS evaluation_status
                FROM skill_observation_batches b JOIN skill_observation_trials t ON t.batch_id=b.id
                LEFT JOIN evaluations e ON e.id=t.evaluation_id
                WHERE b.id=? AND b.scope=? AND b.project_key=?""", (batch_id, str(scope), project_digest)).fetchone()
            if row is None:
                raise KeyError(batch_id)
            if decision == 'retry':
                if db.execute("""SELECT 1 FROM skill_observation_batches WHERE scope=? AND project_key=?
                    AND task_type=? AND id>? LIMIT 1""", (str(scope), project_digest, row['task_type'], batch_id)).fetchone():
                    raise StateConflict('该批次已有后续提案')
                if row['status'] not in ('failed', 'interrupted'):
                    raise StateConflict('只能重跑失败或中断的提炼')
                if len(failed_skill_validations(json.loads(row['repair_history']))) >= SKILL_REPAIR_MAX_ROUNDS:
                    raise StateConflict('该批次已用完三轮 Skill 修复额度，请核对提炼诊断')
                self.require_observation_sources(batch_id, db=db)
                status = 'queued'
                db.execute("UPDATE skill_observation_trials SET status=?,diagnostic=NULL WHERE batch_id=?", (status, batch_id))
            else:
                if (row['status'] not in ('candidate_ready', 'evaluating', 'failed', 'interrupted')
                        or row['evaluation_status'] in ('queued', 'running', 'cancelling')):
                    raise StateConflict('请等当前提炼或评测结束后再关闭批次')
                status = 'rejected'
                db.execute("UPDATE skill_observation_trials SET status=? WHERE batch_id=?", (status, batch_id))
                self.refresh_observation_batch(db, str(scope), row['task_type'], project_digest)
        return {'batch_id': batch_id, 'status': status}

    def remove_skill_observation(self, scope, project_digest, observation_id):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            observation = db.execute('SELECT * FROM skill_observations WHERE id=? AND scope=? AND project_key=?',
                                     (observation_id, str(scope), project_digest)).fetchone()
            if observation is None:
                raise KeyError(observation_id)
            input_key = self._observation_input_key(db, observation)
            has_observation_memories = any(column['name'] == 'source_batch'
                                           for column in db.execute('PRAGMA table_info(memories)'))
            for row in db.execute("""SELECT batch_id,observation_snapshot,trial FROM skill_observation_trials f
                JOIN skill_observation_batches b ON b.id=f.batch_id WHERE b.scope=? AND b.project_key=?""",
                                  (str(scope), project_digest)).fetchall():
                snapshot = json.loads(row['observation_snapshot'])
                retained = [{'id': item['id'], 'input_digest': item['input_digest'],
                             'input_comparison_digest': input_key} if item['id'] == observation_id else item
                            for item in snapshot]
                if snapshot != retained:
                    db.execute('UPDATE skill_observation_trials SET observation_snapshot=? WHERE batch_id=?',
                               (json.dumps(retained, ensure_ascii=False), row['batch_id']))
                if snapshot != retained or observation_id in json.loads(row['trial']).get('regression_observation_ids', []):
                    db.execute("""UPDATE skill_observation_trials SET status='rejected',
                        diagnostic='evidence_deleted',candidate=NULL WHERE batch_id=?
                        AND status IN ('queued','running','candidate_ready','evaluating','failed','interrupted')""",
                               (row['batch_id'],))
                    if has_observation_memories:
                        db.execute("""UPDATE memories SET status='disabled'
                            WHERE source_batch=? AND status IN ('candidate','confirmed')""", (row['batch_id'],))
            db.execute('DELETE FROM skill_observations WHERE id=?', (observation_id,))
            self.refresh_observation_batch(db, str(scope), observation['task_type'], project_digest)

    def archive_large_observation(self):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT id,evidence FROM skill_observations o
                WHERE length(CAST(evidence AS BLOB))>16384
                AND json_type(evidence,'$.archive_digest') IS NULL
                AND NOT EXISTS (SELECT 1 FROM skill_observation_batches b
                    JOIN skill_observation_trials t ON t.batch_id=b.id
                    JOIN json_each(b.observation_ids) ids ON ids.value=o.id)
                ORDER BY id LIMIT 1""").fetchone()
            if row is None:
                return
            raw = row['evidence'].encode()
            evidence = json.loads(raw)
            for key in ('model_calls', 'model_call_ids'):
                if key in evidence:
                    evidence[key + '_count'] = len(evidence.pop(key))
            if 'tools' in evidence:
                evidence['tool_call_count'] = len(evidence['tools'])
                evidence['tools'] = [dict(tool=tool, status=status, **({'reason': reason} if reason is not None else {}))
                                     for tool, status, reason in dict.fromkeys(
                    (entry['tool'], entry['status'], entry.get('reason')) for entry in evidence['tools'])]
            evidence['archive_digest'] = sha256(raw).hexdigest()
            db.execute('INSERT OR REPLACE INTO skill_observation_archives VALUES (?,?)',
                       (row['id'], gzip.compress(raw)))
            db.execute('UPDATE skill_observations SET evidence=? WHERE id=?',
                       (json.dumps(evidence, ensure_ascii=False), row['id']))

    def purge_expired_observations(self):
        with self.session() as db:
            expired = db.execute("""DELETE FROM skill_observations AS o WHERE expires_at<=datetime('now') AND NOT EXISTS (
                SELECT 1 FROM skill_observation_trials f JOIN skill_observation_batches b ON b.id=f.batch_id
                WHERE b.scope=o.scope AND b.project_key=o.project_key AND (
                    EXISTS (SELECT 1 FROM json_each(b.observation_ids) ids WHERE ids.value=o.id)
                    OR EXISTS (SELECT 1 FROM json_each(f.trial,'$.regression_observation_ids') ids WHERE ids.value=o.id))
            ) RETURNING scope,task_type,project_key""").fetchall()
            for scope, task_type, project_key in {tuple(row) for row in expired}:
                self.refresh_observation_batch(db, scope, task_type, project_key)

    @staticmethod
    def observation_sources_deleted(db, batch_id):
        return db.execute("""SELECT 1 FROM skill_observation_trials t WHERE t.batch_id=? AND (
            EXISTS (SELECT 1 FROM json_each(t.observation_snapshot) evidence LEFT JOIN skill_observations o
                ON o.id=json_extract(evidence.value,'$.id') WHERE o.id IS NULL)
            OR EXISTS (SELECT 1 FROM json_each(t.trial,'$.regression_observation_ids') evidence
                LEFT JOIN skill_observations o ON o.id=evidence.value WHERE o.id IS NULL))""", (batch_id,)).fetchone() is not None

    @staticmethod
    def _require_runtime_regression_artifacts(db, artifacts):
        if db.execute("""SELECT 1 FROM json_each(?) a
            LEFT JOIN skill_observations o ON o.id=json_extract(a.value,'$.observation_id')
            LEFT JOIN runtime_tasks task ON task.id=o.runtime_task_id
            WHERE task.status IS NOT 'completed' OR o.status<>'completed' OR NOT o.accepted
                OR o.runtime_artifact_id IS NOT json_extract(a.value,'$.artifact_id')
                OR o.output_digest IS NOT json_extract(a.value,'$.output_digest') LIMIT 1""",
                      (json.dumps(artifacts),)).fetchone():
            raise StateConflict('冻结的 Runtime 回归产物版本已变化')

    def _require_regression_tickets(self, db, scope, ticket_ids_json, plan):
        tickets = db.execute('''SELECT t.source,t.input,t.status FROM json_each(?) ids
            LEFT JOIN tickets t ON t.id=ids.value ORDER BY ids.key''', (ticket_ids_json,)).fetchall()
        expected = [case['digest'] for case in plan['cases'] if case['split'] == 'regression']
        if (len(tickets) != len(expected) or any(
                ticket['status'] not in ('accepted', 'returned')
                or not self.source_in(ticket['source'], scope)
                or sha256(ticket['input'].encode()).hexdigest() != digest
                for ticket, digest in zip(tickets, expected))):
            raise StateConflict('冻结的工单回归材料已变化')

    def require_observation_sources(self, batch_id, *, db=None):
        if db is None:
            with self.session() as connection:
                return self.require_observation_sources(batch_id, db=connection)
        if self.observation_sources_deleted(db, batch_id):
            raise StateConflict('该批次的观察证据已删除')
        frozen = db.execute('''SELECT b.scope,t.observation_snapshot,t.evaluation_plan,
                json_extract(t.trial,'$.regression_ticket_ids') AS regression_ticket_ids
            FROM skill_observation_trials t JOIN skill_observation_batches b ON b.id=t.batch_id
            WHERE t.batch_id=?''', (batch_id,)).fetchone()
        if frozen:
            plan = json.loads(frozen['evaluation_plan'])
            self._require_distinct_observation_inputs(db, json.loads(frozen['observation_snapshot']))
            if frozen['regression_ticket_ids'] is not None:
                self._require_regression_tickets(db, frozen['scope'], frozen['regression_ticket_ids'], plan)
        if db.execute("""SELECT 1 FROM skill_observation_trials f, json_each(f.observation_snapshot) e
            JOIN skill_observations o ON o.id=json_extract(e.value,'$.id')
            JOIN tickets t ON t.id=o.ticket_id
            WHERE f.batch_id=? AND (o.output_digest IS NOT json_extract(e.value,'$.output_digest')
                OR CASE WHEN json_extract(f.evaluation_plan,'$.correction_digest') IS NOT NULL THEN
                    t.status NOT IN ('accepted','returned') OR t.feedback IS NULL
                    OR o.feedback_digest IS NOT json_extract(e.value,'$.feedback_digest')
                ELSE t.status NOT IN ('ready','accepted') OR o.status<>'completed'
                    OR json_extract(t.review,'$.verdict') IS NOT 'pass' END) LIMIT 1""", (batch_id,)).fetchone():
            raise StateConflict('冻结的工单提炼证据已变化')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_tasks'").fetchone():
            if frozen and plan.get('regression_artifacts'):
                self._require_runtime_regression_artifacts(db, plan['regression_artifacts'])
            if db.execute("""SELECT 1 FROM skill_observation_trials t, json_each(t.observation_snapshot) e
                JOIN skill_observations o ON o.id=json_extract(e.value,'$.id')
                LEFT JOIN runtime_tasks task ON task.id=o.runtime_task_id
                WHERE t.batch_id=? AND o.runtime_task_id IS NOT NULL AND (
                    task.status IS NOT 'completed' OR o.status<>'completed'
                    OR o.runtime_artifact_id IS NOT json_extract(e.value,'$.runtime_artifact_id')
                    OR o.output_digest IS NOT json_extract(e.value,'$.output_digest')) LIMIT 1""", (batch_id,)).fetchone():
                raise StateConflict('冻结的 Runtime 提炼证据已变化')

    def observation_trial_for_evaluation(self, batch_id):
        with self.session() as db:
            row = db.execute("""SELECT b.id,b.scope,b.project_key,f.evaluation_plan,f.trial,f.candidate,f.evaluation_id
                FROM skill_observation_trials f JOIN skill_observation_batches b ON b.id=f.batch_id
                WHERE b.id=? AND f.candidate IS NOT NULL""", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(batch_id)
            return dict(row) | {name: json.loads(row[name]) for name in ('trial', 'evaluation_plan')}

    def observation_batches_ready_for_evaluation(self, model, scopes):
        scopes = {str(scope) for scope in scopes}
        with self.session() as db:
            budget = self.daily_budget(db)
            if budget['limit'] is None or budget['used'] >= budget['limit']:
                return []
            rows = db.execute("""SELECT b.id,b.scope,b.project_key FROM skill_observation_trials f
                JOIN skill_observation_batches b ON b.id=f.batch_id
                JOIN inbox_policies p ON p.source=b.scope AND p.model=? AND NOT p.paused
                WHERE f.status='candidate_ready' AND json_extract(f.evaluation_plan,'$.model')=?
                AND NOT EXISTS (SELECT 1 FROM json_each(f.observation_snapshot) evidence
                    LEFT JOIN skill_observations o ON o.id=json_extract(evidence.value,'$.id') WHERE o.id IS NULL)
                ORDER BY b.id""", (model, model))
            ready = []
            for row in rows:
                if row['scope'] not in scopes:
                    continue
                key = self._observation_policy_key(row['scope'], row['project_key'])
                if db.execute('SELECT 1 FROM skill_observation_policies WHERE scope=? AND observe_enabled AND extract_enabled',
                              (key,)).fetchone():
                    ready.append(row['id'])
            return ready

    def observation_trial_evidence(self, job):
        with self.session() as db:
            trial = db.execute("""SELECT json_extract(trial,'$.regression_ticket_ids') AS regression_ticket_ids
                FROM skill_observation_trials WHERE batch_id=? AND status='running'""", (job['id'],)).fetchone()
            if trial is None:
                raise StateConflict('提炼批次已停止')
            plan = job['evaluation_plan']
            if trial['regression_ticket_ids'] is not None:
                self._require_regression_tickets(db, job['scope'], trial['regression_ticket_ids'], plan)
            if plan.get('regression_artifacts'):
                self._require_runtime_regression_artifacts(db, plan['regression_artifacts'])
            evidence = []
            eligibility = self._observation_eligibility(job['project_key'], db=db)
            self._require_distinct_observation_inputs(db, job['observation_snapshot'])
            if plan.get('correction_digest'):
                eligibility = """o.expires_at>datetime('now') AND EXISTS (SELECT 1 FROM tickets t
                    WHERE t.id=o.ticket_id AND t.status IN ('accepted','returned') AND t.feedback IS NOT NULL)"""
            for snapshot in job['observation_snapshot']:
                row = db.execute(f'SELECT o.* FROM skill_observations o WHERE o.id=? AND {eligibility}',
                                 (snapshot['id'],)).fetchone()
                if row is None or dict(row) != snapshot:
                    raise StateConflict('冻结后的观察证据已变化或过期')
                if row['ticket_id'] is not None:
                    ticket = db.execute('SELECT * FROM tickets WHERE id=?', (row['ticket_id'],)).fetchone()
                    output = ticket['edited'] if ticket['edited'] is not None else ticket['revision'] or ticket['draft']
                    feedback = ticket['feedback']
                    if feedback and sha256(feedback.encode()).hexdigest() != row['feedback_digest']:
                        raise StateConflict('冻结后的反馈已变化')
                    data = {'input': ticket['input'], 'output': output, 'feedback': feedback,
                            'status': ticket['status']}
                    metadata = json.loads(row['evidence']) if row['evidence'] is not None else {}
                    data['trace'] = {'steps': json.loads(row['steps']),
                                     'review_verdict': metadata.get('review_verdict')}
                    summary = metadata.get('edit_summary')
                    if summary:
                        original = ticket['revision'] or ticket['draft']
                        if (original is None or sha256(original.encode()).hexdigest() != summary['original_digest']
                                or output is None or sha256(output.encode()).hexdigest() != row['output_digest']):
                            raise StateConflict('冻结后的编辑差异已变化')
                        data |= {'original_output': original, 'edit_summary': summary}
                else:
                    artifact = db.execute("""SELECT a.session_id,m.id,m.content FROM runtime_artifacts a
                        JOIN runtime_messages m ON a.session_id=m.session_id AND a.content_ref='runtime-message://' || m.id
                        WHERE a.id=? AND a.task_id=?""", (row['runtime_artifact_id'], row['runtime_task_id'])).fetchone()
                    inputs = [item['content'] for item in db.execute("""SELECT content FROM runtime_messages
                        WHERE session_id=? AND id<? AND role='user' ORDER BY id""", (artifact['session_id'], artifact['id']))]
                    data = {'input': inputs, 'output': artifact['content'], 'trace': json.loads(row['evidence'])}
                evidence.append({'observation_id': row['id'], 'skill_version': row['skill_version'],
                                 'accepted': bool(row['accepted']), **data})
            return evidence

    def finish_observation_trial(self, batch_id, status, *, candidate=None, candidate_kind=None, diagnostic=None):
        if candidate is not None and candidate_kind == 'new':
            from ..skills.registry import initialize_version_tables
            initialize_version_tables(self)
        with self.session() as db:
            changed = db.execute("""UPDATE skill_observation_trials SET status=?,candidate=?,candidate_kind=?,diagnostic=?
                                    WHERE batch_id=? AND status='running'""",
                                 (status, candidate, candidate_kind, diagnostic, batch_id))
            if changed.rowcount and candidate is not None and candidate_kind == 'new':
                from ..skills.identity import register
                register(db, f'observation:{batch_id}', 'personal', {'kind': 'observation', 'batch_id': batch_id})
            if changed.rowcount and status in ('no_change', 'failed'):
                scope, task_type, project = db.execute('''SELECT scope,task_type,project_key
                    FROM skill_observation_batches WHERE id=?''', (batch_id,)).fetchone()
                self.refresh_observation_batch(db, scope, task_type, project)

    def record_observation_repair_attempt(self, batch_id, record):
        with self.session() as db:
            db.execute("""UPDATE skill_observation_trials
                SET repair_history=json_insert(repair_history,'$[#]',json(?))
                WHERE batch_id=? AND status='running'""", (json.dumps(record, ensure_ascii=False), batch_id))

    def list(self):
        with self.session() as db:
            tickets = [dict(row) for row in db.execute(
                "SELECT id,source,status,attempts,skill_version,error,superseded_by,review_resume FROM tickets ORDER BY id DESC")]
            for ticket in tickets:
                checkpoint = ticket.pop('review_resume')
                if ticket['status'] == 'budget_paused':
                    checkpoint = json.loads(checkpoint)
                    ticket['budget_pause'] = {'reason': checkpoint['budget_pause'], 'stage': checkpoint['stage']}
                    ticket['usage'] = self.usage(db, 'ticket', ticket['id'], reveal=False)
            return tickets

    def get(self, ticket_id):
        with self.session() as db:
            row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if row is None:
                raise KeyError(ticket_id)
            ticket = dict(row)
            predecessor = db.execute('SELECT id FROM tickets WHERE superseded_by=?', (ticket_id,)).fetchone()
            ticket['replaces'] = predecessor['id'] if predecessor else None
            ticket["events"] = [dict(event) for event in db.execute(
                "SELECT status,detail,at FROM events WHERE ticket_id=? ORDER BY id", (ticket_id,))]
            ticket["previous_attempts"] = [dict(attempt) for attempt in db.execute(
                "SELECT attempt,status,draft,revision,review,error FROM attempt_history WHERE ticket_id=? ORDER BY attempt",
                (ticket_id,))]
            ticket['context_by_attempt'] = [dict(attempt=row['attempt'], **json.loads(row['provenance']))
                                            for row in db.execute('''SELECT attempt,provenance FROM attempt_context
                                                WHERE ticket_id=? ORDER BY attempt''', (ticket_id,))]
            ticket['review_history'] = [dict(attempt=row['attempt'], stage=row['stage'],
                                             **json.loads(row['assessment'])) for row in db.execute('''
                SELECT attempt,stage,assessment FROM ticket_reviews
                WHERE ticket_id=? ORDER BY attempt,rowid''', (ticket_id,))]
            ticket['usage'] = self.usage(db, 'ticket', ticket_id, reveal=True)
            return ticket

    def start_call(self, kind, owner, attempt, arm, model, stage, *, budget=None, automatic=False, authorize=None):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if authorize is not None:
                authorize(db)
            budget_owner = bucket = None
            if budget is not None:
                budget_owner, bucket, limit = budget
                call_budget = self.dispatch_budget(db, kind, budget_owner, bucket, limit)
                if call_budget['used'] >= call_budget['limit']:
                    raise DispatchBudgetReached('dispatch_budget_exhausted', stage)
            if automatic and not self._reserve_automatic_call(db):
                raise DispatchBudgetReached('daily_dispatch_budget_exhausted', stage)
            call_id = db.execute('''INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket)
                              VALUES (?,?,?,?,?,?,?,?)''',
                              (kind, owner, attempt, arm, model, stage, budget_owner, bucket)).lastrowid

            from ..observability.trace_context import record_dispatch
            record_dispatch(db, call_id, kind, automatic)
            return call_id

    @staticmethod
    def dispatch_budget(db, kind, owner, bucket, limit):
        addition = db.execute('SELECT calls FROM dispatch_budget_additions WHERE kind=? AND owner=?',
                              (kind, owner)).fetchone()
        if kind == 'ticket':
            # 旧版手动重试可能未写预算归属，工单全部派发仍须累计。
            used = db.execute("SELECT COUNT(*) FROM model_calls WHERE kind='ticket' AND owner=?",
                              (owner,)).fetchone()[0]
        else:
            used = db.execute('''SELECT COUNT(*) FROM model_calls WHERE kind=? AND budget_owner=?
                AND budget_bucket=?''',
                              (kind, owner, bucket)).fetchone()[0]
        return {'used': used, 'limit': limit + (addition['calls'] if addition else 0)}

    @staticmethod
    def add_dispatch_budget(db, kind, owner, calls):
        if calls:
            db.execute('''INSERT INTO dispatch_budget_additions VALUES (?,?,?)
                          ON CONFLICT(kind,owner) DO UPDATE SET calls=calls+excluded.calls''', (kind, owner, calls))

    def finish_call(self, call_id, reason, tokens, elapsed, *, tokens_partial=False, token_usage=None, save_result=None):
        with self.session() as db:
            db.execute('UPDATE model_calls SET stop_reason=?,tokens=?,elapsed_seconds=?,tokens_partial=?,token_usage=? WHERE id=?',
                       (reason, tokens, elapsed, tokens_partial,
                        token_usage.model_dump_json() if token_usage is not None else None, call_id))
            if save_result is not None:
                save_result(db)

    @staticmethod
    def call_usage(rows):
        usage = {'attempted_dispatches': len(rows),
                 'tokens': sum(row['tokens'] for row in rows) if rows and all(row['tokens'] is not None and not row['tokens_partial'] for row in rows) else None,
                 'reported_tokens': sum(row['tokens'] for row in rows if row['tokens'] is not None)
                 if any(row['tokens'] is not None for row in rows) else None,
                 'unreported_dispatches': sum(row['tokens'] is None for row in rows),
                 'partially_reported_dispatches': sum(row['tokens_partial'] for row in rows),
                 'elapsed_call_seconds': round(sum(row['elapsed_seconds'] for row in rows), 3)
                 if rows and all(row['elapsed_seconds'] is not None for row in rows) else None}
        if any(row.get('token_usage') for row in rows):
            from ..domain.usage import aggregate_token_usage

            usage['token_breakdown'] = aggregate_token_usage([
                json.loads(row['token_usage']) if row.get('token_usage') else None for row in rows])
        return usage

    @staticmethod
    def usage(db, kind, owner, *, reveal, resumed_from=None):
        calls = '''SELECT owner,attempt,arm,model,stage,stop_reason,tokens,elapsed_seconds,tokens_partial,token_usage
                   FROM model_calls WHERE kind=? AND owner IN ({owners}) ORDER BY id'''
        if resumed_from is not None:
            query = '''WITH RECURSIVE runs(id) AS (
                SELECT ?
                UNION ALL
                SELECT json_extract(e.payload,'$.resumed_from')
                FROM runs JOIN evaluations e ON e.id=runs.id
                WHERE json_extract(e.payload,'$.resumed_from') IS NOT NULL)
            ''' + calls.format(owners='SELECT id FROM runs UNION ALL SELECT ?')
            rows = [dict(row) for row in db.execute(query, (resumed_from, kind, owner))]
        else:
            rows = [dict(row) for row in db.execute(calls.format(owners='?'), (kind, owner))]
        usage = Store.call_usage(rows)
        if kind == 'evaluation':
            preflight = [row for row in rows if row['attempt'] == 0]
            formal = [row for row in rows if row['attempt'] > 0]
            usage['phases'] = {'preflight': Store.call_usage(preflight), 'formal': Store.call_usage(formal)}
            usage['formal_started_runs'] = len({row['owner'] for row in formal})
            groups = {}
            for row in formal:
                groups.setdefault(str(row['attempt']), {}).setdefault(row['arm'], []).append(row)
            usage['case_usage'] = {case: {arm: Store.call_usage(calls) for arm, calls in arms.items()}
                                   for case, arms in groups.items()}
        if reveal:
            usage['calls'] = [{key: value for key, value in row.items() if key != 'owner'} for row in rows]
        return usage

    def replace(self, old_id, new_id, inbox, model_id, skill_version):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM tickets WHERE id=?', (old_id,)).fetchone()
            new = db.execute('SELECT * FROM tickets WHERE id=?', (new_id,)).fetchone()
            if old is None or new is None:
                raise KeyError(old_id if old is None else new_id)
            if any(not self.source_in(ticket['source'], inbox) for ticket in (old, new)) or not db.execute(
                    'SELECT 1 FROM inbox_policies WHERE source=? AND model=?', (str(inbox), model_id)).fetchone():
                raise StateConflict('Both snapshots must be from the same currently authorized inbox')
            if old['status'] == 'running':
                raise StateConflict('Cancel the running ticket before replacing it')
            if (old['superseded_by'] is not None or new['status'] not in ('observed', 'queued') or new['attempts']
                    or old['digest'] == new['digest']
                    or db.execute('SELECT 1 FROM tickets WHERE superseded_by=?', (new_id,)).fetchone()):
                raise StateConflict('Replacement requires a current old ticket and a distinct, unused input snapshot')
            db.execute("UPDATE tickets SET status='superseded',superseded_by=?,auto_queued=0 WHERE id=?",
                       (new_id, old_id))
            self.log(db, old_id, 'superseded', f'Ticket {new_id} replaced the {old["status"]} ticket')
            db.execute("UPDATE tickets SET status='queued',auto_queued=0,skill_version=? WHERE id=?",
                       (skill_version, new_id))
            self.log(db, new_id, 'queued', f'Replaces ticket {old_id}')

    def record_context(self, ticket, stage, provenance):
        with self.session() as db:
            db.execute('''INSERT INTO attempt_context VALUES (?,?,?)
                          ON CONFLICT(ticket_id,attempt) DO UPDATE SET provenance=json_patch(
                            attempt_context.provenance, excluded.provenance)''',
                       (ticket['id'], ticket['attempts'], json.dumps(
                           (provenance if stage == 'Execution' else {}) | {'stages': {stage: provenance}})))

    def change(self, ticket_id, before, after, *, detail=None, review_stage=None, review_repair=None,
               observation=None, review_resume=None, **fields):
        allowed = {"draft", "revision", "review", "edited", "feedback", "error"}
        if fields.keys() - allowed:
            raise ValueError("Unknown ticket field")
        if after != 'running':
            fields['review_resume'] = json.dumps(review_resume) if review_resume is not None else None
        assignments = ",".join(["status=?", *(f"{name}=?" for name in fields)])
        with self.session() as db:
            if not db.execute(f"UPDATE tickets SET {assignments} WHERE id=? AND status=?",
                              (after, *fields.values(), ticket_id, before)).rowcount:
                if not db.execute("SELECT 1 FROM tickets WHERE id=?", (ticket_id,)).fetchone():
                    raise KeyError(ticket_id)
                raise StateConflict(f"Ticket is no longer {before}")
            if review_stage is not None:
                db.execute('''INSERT INTO ticket_reviews(ticket_id,attempt,stage,assessment)
                              SELECT id,attempts,?,review FROM tickets WHERE id=?''',
                           (review_stage, ticket_id))
            self.log(db, ticket_id, after, detail)
            if observation is not None:
                ticket = db.execute('SELECT * FROM tickets WHERE id=?', (ticket_id,)).fetchone()
                self._observe_ticket(db, ticket, *observation)
            if review_repair is not None:
                scope, trigger, max_rounds = review_repair
                db.execute('''INSERT INTO repair_runs(kind,scope,status,max_rounds,trigger)
                              VALUES ('harness_review_format',?,'queued',?,?)''',
                           (str(scope), max_rounds, json.dumps(trigger, ensure_ascii=False)))

    def requeue(self, ticket_id, before, *, extra_calls=0):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if before == 'budget_paused':
                row = db.execute("SELECT review_resume FROM tickets WHERE id=? AND status='budget_paused'", (ticket_id,)).fetchone()
                if row is None:
                    raise StateConflict('工单已续跑')
                checkpoint = json.loads(row['review_resume'])
                if checkpoint['budget_pause'] == 'dispatch_budget_exhausted' and not extra_calls:
                    raise StateConflict('请先为该工单明确追加模型派发额度')
                daily = self.daily_budget(db)
                if daily['limit'] is None or daily['used'] >= daily['limit']:
                    raise StateConflict('当日共享模型额度已用完')
                self.add_dispatch_budget(db, 'ticket', ticket_id, extra_calls)
            elif extra_calls:
                raise StateConflict('仅可为因预算暂停的工单追加额度')
            row = db.execute("""UPDATE tickets SET status='queued',auto_queued=0,
                              review_resume=CASE WHEN status IN ('failed','budget_paused') THEN review_resume END WHERE id=? AND status=?
                              RETURNING attempts,draft,revision,review,error,review_resume""", (ticket_id, before)).fetchone()
            if row is None:
                raise StateConflict(f"Ticket is no longer {before}")
            if row['attempts'] and before != 'budget_paused':
                db.execute("INSERT INTO attempt_history VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                           (ticket_id, row['attempts'], before, row['draft'], row['revision'], row['review'], row['error']))
                if row['review_resume'] is None:
                    db.execute("UPDATE tickets SET draft=NULL,revision=NULL,review=NULL,error=NULL WHERE id=?", (ticket_id,))
            self.log(db, ticket_id, 'queued', 'Queued by user')

    def claim(self, source, model_id='test'):
        return self.claim_from((source,), model_id)

    def has_unresolved_ticket(self):
        with self.session() as db:
            return db.execute("""SELECT 1 FROM tickets WHERE status IN
                ('running','budget_paused','needs_input','needs_review','ready','interrupted') LIMIT 1""").fetchone() is not None

    def has_runnable_ticket(self, sources, model_id):
        with self.session() as db:
            return self._next_ticket(db, sources, model_id) is not None

    def _next_ticket(self, db, sources, model_id):
        sources = set(sources)
        allowed = {Path(row['source']): row
                   for row in db.execute('SELECT source,intake_enabled,paused FROM inbox_policies WHERE model=?', (model_id,))
                   if Path(row['source']) in sources}
        budget = self.daily_budget(db)
        can_auto = budget['limit'] is not None and budget['used'] < budget['limit']
        return next((row['id'] for row in db.execute('''SELECT id,source,auto_queued,review_resume FROM tickets
                     WHERE status='queued' AND (auto_queued=0 OR ?) ORDER BY id''', (can_auto,))
                     if any(self.source_in(row['source'], inbox) and (not row['auto_queued'] or (
                         not policy['paused'] and (policy['intake_enabled'] or row['review_resume'] is not None)))
                            for inbox, policy in allowed.items())), None)

    def claim_from(self, sources, model_id):
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            candidate = self._next_ticket(db, sources, model_id)
            row = db.execute("""UPDATE tickets SET status='running', attempts=attempts+
                CASE WHEN json_extract(review_resume,'$.budget_pause') IS NULL THEN 1 ELSE 0 END, error=NULL
                WHERE id=? AND NOT EXISTS (SELECT 1 FROM tickets WHERE status='running') RETURNING *""",
                (candidate,)).fetchone()
            if row:
                self.log(db, row['id'], 'running')
                return dict(row)
            return None

    @staticmethod
    def _runtime_replay_hook_context(db, task_id, attempt_id, through_turn):
        rows = db.execute('''SELECT m.id,m.content,m.name,
                (SELECT COUNT(*) FROM runtime_messages u WHERE u.session_id=m.session_id
                    AND u.role='user' AND u.id<m.id) AS input_turn
            FROM runtime_messages m JOIN runtime_sessions s ON s.id=m.session_id
            WHERE s.task_id=? AND s.attempt_id=? AND s.role='executor' AND m.role='hook_context'
            ORDER BY m.id''', (task_id, attempt_id))
        return [row for row in rows if through_turn is None or row['input_turn'] <= through_turn]

    @staticmethod
    def _runtime_replay_hook_signature(db, rows):
        signature = []
        for row in rows:
            content = row['content']
            attachments = db.execute('SELECT path,sha256 FROM runtime_hook_context_files WHERE message_id=?',
                                     (row['id'],)).fetchall()
            for attachment in attachments:
                path = Path(attachment['path'])
                digest = attachment['sha256']
                display_path = str(path).replace('<system-reminder>', '&lt;system-reminder>').replace(
                    '</system-reminder>', '&lt;/system-reminder>')
                prefix = '<system-reminder>\n工具批次 Hook 附加上下文：\n完整附加上下文已保存至 '
                header = f'{prefix}{display_path}。以下为开头预览。\n'
                if not digest or content.count(header) != 1:
                    return None
                try:
                    if path.resolve(strict=True) != path or not path.is_file():
                        return None
                    with path.open('rb') as stream:
                        if file_digest(stream, 'sha256').hexdigest() != digest:
                            return None
                except (OSError, RuntimeError):
                    return None
                content = content.replace(header, f'{prefix}SHA-256:{digest}。以下为开头预览。\n', 1)
            signature.append((row['input_turn'], row['name'], content, len(attachments)))
        return signature

    @staticmethod
    def runtime_replay_snapshot(db, task_id, session_id, status):
        replay = db.execute('''SELECT s.attempt_id, json_extract(r.trigger, '$.evidence.attempt_ids[#-1]') AS origin_id,
                json_extract(h.value, '$.expected_turns') AS expected_turns,
                json_extract(h.value, '$.continuation_turns') AS continuation_turns
            FROM runtime_sessions s JOIN repair_runs r
                ON r.kind='runtime_harness' AND r.status='cli_replay_running'
            JOIN json_each(r.history) h
                ON json_extract(h.value,'$.stage')='cli_replay_started'
                AND json_extract(h.value,'$.replay_task_id')=s.task_id
                AND json_extract(h.value,'$.replay_attempt_id')=s.attempt_id
            WHERE s.id=? AND s.task_id=? AND s.role='executor'
            AND (json_extract(h.value, '$.expected_turns')>1 OR NOT EXISTS (
                SELECT 1 FROM runtime_events e WHERE e.task_id=s.task_id
                    AND e.session_id=s.id AND e.type='session_finished'))''', (session_id, task_id)).fetchone()
        if replay is None:
            return None
        evidence = {'replay_attempt_ids': [replay['attempt_id']], **{
            key: [row[0] for row in db.execute(
                f'SELECT id FROM {table} WHERE task_id=? AND session_id=? ORDER BY id', (task_id, session_id))]
            for key, table in (('replay_model_call_ids', 'runtime_model_calls'),
                               ('replay_tool_call_ids', 'runtime_tool_calls'),
                               ('replay_artifact_ids', 'runtime_artifacts'))
        }}
        if expected := replay['expected_turns']:
            completed = db.execute("""SELECT COUNT(*) FROM runtime_events WHERE session_id=?
                AND type='session_finished' AND json_extract(detail,'$.status') IN ('completed','output_limit')""",
                (session_id,)).fetchone()[0]
            # Called before the current finish event is written.
            if completed + 1 != expected:
                evidence['replay_diagnostic'] = 'replay_turns_incomplete'
                if status in {'completed', 'output_limit'}:
                    continuation_turns = json.loads(replay['continuation_turns'] or '[]')
                    if (status == 'output_limit') != (completed + 2 in continuation_turns):
                        evidence['replay_diagnostic'] = 'replay_boundary_changed'
            evidence.update(replay_expected_turns=expected, replay_turn=completed + 1)
        if replay['origin_id'] is not None:
            if expected:
                originals = Store.runtime_replay_writes(db, task_id, replay['origin_id'])
                written = Store.runtime_replay_writes(db, task_id, replay['attempt_id'])
                def write_key(row):
                    return row['input_turn'], row.get('path'), row.get('sha256'), row['status'], row.get('before_sha256')

                original_keys = [write_key(row) for row in originals if row['input_turn'] <= completed + 1]
                if Counter(original_keys) != Counter(map(write_key, written)):
                    evidence.update(replay_diagnostic='replay_write_evidence_changed',
                                    replay_write_diagnostic='replay_write_evidence_changed')
            original_reads = Store.runtime_repair_original_reads(db, task_id, replay['origin_id'])
            if expected:
                original_reads = [row for row in original_reads if row['input_turn'] <= completed + 1]
            if original_reads or expected:
                replay_reads = Store.runtime_repair_original_reads(db, task_id, replay['attempt_id'])

                def read_key(row):
                    return (row['input_turn'] if expected else None, row['path'])

                original_paths = {read_key(row) for row in original_reads}
                original_pairs = {(read_key(row), row['sha256']) for row in original_reads}
                replay_pairs = {(read_key(row), row['sha256']) for row in replay_reads}
                missing_reads = [row['id'] for row in original_reads
                                 if (read_key(row), row['sha256']) not in replay_pairs]
                changed_reads = [row['id'] for row in replay_reads
                                 if (expected or read_key(row) in original_paths)
                                 and (read_key(row), row['sha256']) not in original_pairs]
                if expected:
                    actual_writes = {(row['input_turn'], row['path']): row for row in written
                                     if row['status'] in {'new_file', 'edit'}}
                    changed_reads.extend(row['id'] for row in replay_reads if row['id'] not in changed_reads
                                         and read_key(row) in actual_writes
                                         and not Store.replay_mutation_read_matches(row, actual_writes[read_key(row)]))
                if missing_reads:
                    evidence.update(replay_diagnostic='replay_read_evidence_missing',
                                    replay_missing_original_read_call_ids=missing_reads)
                if changed_reads:
                    evidence.update(replay_diagnostic='replay_read_evidence_changed',
                                    replay_changed_read_call_ids=changed_reads)
                if missing_reads or changed_reads:
                    evidence['replay_read_diagnostic'] = evidence['replay_diagnostic']
            through_turn = evidence.get('replay_turn')
            original_hooks = Store._runtime_replay_hook_context(db, task_id, replay['origin_id'], through_turn)
            replay_hooks = Store._runtime_replay_hook_context(db, task_id, replay['attempt_id'], None)
            if original_hooks or replay_hooks:
                evidence.update(replay_original_hook_message_ids=[row['id'] for row in original_hooks],
                                replay_hook_message_ids=[row['id'] for row in replay_hooks])
                original_context = Store._runtime_replay_hook_signature(db, original_hooks)
                replay_context = Store._runtime_replay_hook_signature(db, replay_hooks)
                hook_diagnostic = None
                if original_context is None or replay_context is None:
                    hook_diagnostic = 'replay_hook_attachment_unverified'
                elif original_context != replay_context:
                    hook_diagnostic = 'replay_hook_context_changed'
                if hook_diagnostic:
                    evidence.update(replay_diagnostic=hook_diagnostic, replay_hook_diagnostic=hook_diagnostic)
        return evidence

    @staticmethod
    def runtime_replay_waiting_for_resume(db, task_id, attempt_id):
        return db.execute("""SELECT s.id FROM runtime_sessions s JOIN runtime_tasks t ON t.id=s.task_id
            WHERE t.id=? AND s.attempt_id=? AND s.role='executor' AND t.status='paused' AND s.status='paused'
                AND NOT EXISTS (SELECT 1 FROM runtime_model_calls c WHERE c.session_id=s.id)
                AND NOT EXISTS (SELECT 1 FROM runtime_events e
                                WHERE e.session_id=s.id AND e.type='session_finished')""",
            (task_id, attempt_id)).fetchone()

    @staticmethod
    def runtime_replay_finish(db, task_id, attempt_id, *, expected_turns=None):
        use_latest = expected_turns is not None and expected_turns > 1
        return db.execute('''SELECT e.id,e.task_id,e.session_id,e.detail FROM runtime_events e
            JOIN runtime_sessions s ON s.id=e.session_id AND s.task_id=e.task_id
            WHERE e.task_id=? AND s.attempt_id=? AND s.role='executor' AND e.type='session_finished'
            ORDER BY CASE WHEN ? THEN -e.id ELSE e.id END LIMIT 1''', (task_id, attempt_id, use_latest)).fetchone()

    @staticmethod
    def runtime_replay_reply_ids(db, finish):
        event_id, task_id, session_id, _ = finish
        return [row[0] for row in db.execute('''
            SELECT DISTINCT a.id FROM runtime_events e JOIN runtime_artifacts a
                ON a.id=json_extract(e.detail,'$.artifact_id') AND a.session_id=e.session_id AND a.task_id=e.task_id
            WHERE e.task_id=? AND e.session_id=? AND e.type='artifact_written' AND e.id<?
            ORDER BY a.id''', (task_id, session_id, event_id))]

    @staticmethod
    def runtime_replay_finish_evidence(db, finish, detail, *, expected_turns=None, snapshot_required=False,
                                       has_artifacts=True):
        finish_id, _, session_id, _ = finish
        context_events = Store._runtime_replay_context_events(db, session_id, before_event_id=finish_id)
        context_evidence = {}
        if context_events:
            context_evidence = {'replay_diagnostic': 'replay_context_changed',
                                'replay_context_events': [{'id': event_id, 'type': event_type}
                                                          for event_id, event_type in context_events]}
        snapshot = detail.get('replay_evidence')
        if isinstance(snapshot, dict) and (not snapshot_required or all(
            isinstance(snapshot.get(key), list) for key in ('replay_attempt_ids', 'replay_model_call_ids',
                                                            'replay_tool_call_ids', 'replay_artifact_ids')
        )):
            turn = snapshot.get('replay_turn')
            if expected_turns is None or (
                snapshot.get('replay_expected_turns') == expected_turns
                and type(turn) is int and 1 <= turn <= expected_turns
                and (turn == expected_turns or snapshot.get('replay_diagnostic'))
            ):
                return snapshot | {'evidence_status': 'complete'} | context_evidence
        evidence = {'evidence_status': 'partial'}
        if expected_turns is not None:
            evidence['replay_diagnostic'] = 'replay_turn_evidence_missing'
        elif snapshot_required:
            evidence['replay_diagnostic'] = 'replay_snapshot_missing'
        if has_artifacts:
            evidence['replay_artifact_ids'] = Store.runtime_replay_reply_ids(db, finish)
        return evidence | context_evidence

    @staticmethod
    def reconcile_runtime_cli_replays(db, reason):
        rows = db.execute(
            "SELECT id,history FROM repair_runs WHERE kind='runtime_harness' AND status='cli_replay_running'"
        ).fetchall()
        if not rows:
            return
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for repair_id, saved_history in rows:
            history = json.loads(saved_history)
            started = next((entry for entry in reversed(history) if entry.get('stage') == 'cli_replay_started'), {})
            evidence = {key: started[key] for key in ('replay_task_id', 'replay_attempt_id')
                        if started.get(key) is not None}
            finish = None
            if len(evidence) == 2 and {'runtime_sessions', 'runtime_events'} <= tables:
                finish = Store.runtime_replay_finish(db, evidence['replay_task_id'], evidence['replay_attempt_id'],
                                                     expected_turns=started.get('expected_turns'))
                if finish is None:
                    if started.get('initial_pause') and Store.runtime_replay_waiting_for_resume(
                            db, evidence['replay_task_id'], evidence['replay_attempt_id']):
                        continue
                    evidence['replay_diagnostic'] = 'replay_finish_missing'
            status, error = 'cli_replay_failed', reason
            result = {'status': 'interrupted', 'reason': reason}
            if finish is not None:
                event_id, _, _, detail = finish
                result = json.loads(detail)
                evidence.update(replay_finish_event_id=event_id, replay_attempt_ids=[evidence['replay_attempt_id']])
                evidence.update(Store.runtime_replay_finish_evidence(
                    db, finish, result, expected_turns=started.get('expected_turns'),
                    snapshot_required=started.get('snapshot_required', False),
                    has_artifacts='runtime_artifacts' in tables,
                ))
                error = None
                if result['status'] == 'completed' and 'replay_diagnostic' not in evidence:
                    status = 'cli_replay_passed'
            history.append({'stage': 'cli_replay_finished', 'task_status': result['status'],
                            'reason': result['reason'], 'production_applied': True,
                            **({'evidence_status': 'partial' if evidence else 'unavailable'} | evidence)})
            db.execute('''UPDATE repair_runs SET status=?,error=?,history=?,
                          updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='cli_replay_running' ''',
                       (status, error, json.dumps(history, ensure_ascii=False), repair_id))

    def recover(self):
        with self.session() as db:
            db.execute("UPDATE skill_observation_trials SET status='interrupted',diagnostic='service_stopped' WHERE status='running'")
            db.execute("UPDATE model_calls SET stop_reason='interrupted' WHERE stop_reason='pending'")
            self.interrupt_repairs(db, 'service_stopped')
            rows = db.execute("""UPDATE tickets SET status='interrupted', review_resume=NULL, error='Service stopped before completion'
                                 WHERE status='running' RETURNING id""").fetchall()
            for row in rows:
                self.log(db, row[0], 'interrupted', 'Service stopped before completion')

    @staticmethod
    def interrupt_repairs(db, reason):
        Store.reconcile_runtime_cli_replays(db, reason)
        db.execute('''WITH latest_replays AS (
                          SELECT id, (SELECT '$[' || key || ']'
                                      FROM json_each(history)
                                      WHERE json_extract(value, '$.stage')='isolated_replay'
                                      ORDER BY key DESC LIMIT 1) AS replay_path
                          FROM repair_runs WHERE kind='runtime_harness' AND status='needs_review'
                      )
                      UPDATE repair_runs AS repair
                      SET history=json_set(repair.history, replay_path || '.verdict', 'interrupted',
                                           replay_path || '.error', ?), updated_at=CURRENT_TIMESTAMP
                      FROM latest_replays
                      WHERE repair.id=latest_replays.id
                        AND json_extract(repair.history, replay_path || '.verdict')='running' ''', (reason,))
        db.execute('''UPDATE repair_runs SET history=json_set(history,
                          '$[#-1].history[#-1].status', 'interrupted', '$[#-1].history[#-1].error', ?)
                      WHERE kind='runtime_harness' AND status='running'
                        AND json_extract(history, '$[#-1].stage')='proposal'
                        AND json_extract(history, '$[#-1].history[#-1].status')='running' ''', (reason,))
        db.execute('''UPDATE repair_runs SET status='interrupted',error=?,updated_at=CURRENT_TIMESTAMP
                      WHERE status IN ('queued','running')''', (reason,))

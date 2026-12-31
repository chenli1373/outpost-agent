"""Correlate control-plane receipts in the transaction that produced them."""
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4
from datetime import datetime, timezone
import json
import re
import hashlib

from .trace_archive import unpack

def _now():
    return datetime.now(timezone.utc).isoformat()


_SECRET_PATTERN = re.compile(
    r'(?i)(bearer\s+|(?:api[_-]?key|token|password|secret)\s*[:=]\s*)[^\s,;]+')


def _safe_summary(value):
    # Trace is a control-plane index, not a transcript or an error dump.
    if value is None:
        return None
    text = str(value).replace('\x00', ' ')
    text = _SECRET_PATTERN.sub(lambda match: match.group(1) + '[redacted]', text)
    return text[:300]


def _bounded_json(value, limit=2000):
    """Serialize evidence without ever storing truncated, invalid JSON."""
    raw = json.dumps(value or {}, ensure_ascii=False, sort_keys=True, default=str)
    raw_bytes = raw.encode('utf-8')
    if len(raw_bytes) <= limit:
        return raw
    marker = {
        'truncated': True,
        'sha256': hashlib.sha256(raw_bytes).hexdigest(),
        'bytes': len(raw_bytes),
    }
    return json.dumps(marker, ensure_ascii=False, sort_keys=True)

_current = ContextVar('outpost_trace', default=None)


def current_trace_id():
    return _current.get()


@contextmanager
def scope(trace_id):
    token = _current.set(trace_id)
    try:
        yield
    finally:
        _current.reset(token)


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS traces(
            trace_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, entry TEXT NOT NULL,
            session_id INTEGER, parent_trace_id TEXT REFERENCES traces(trace_id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS trace_tasks(
            task_id INTEGER PRIMARY KEY, trace_id TEXT NOT NULL REFERENCES traces);
        CREATE TABLE IF NOT EXISTS trace_operations(
            operation_id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
            trace_id TEXT NOT NULL REFERENCES traces, parent_operation_id TEXT REFERENCES trace_operations,
            kind TEXT NOT NULL, receipt INTEGER, task_id INTEGER, session_id INTEGER, attempt_id INTEGER,
            status TEXT NOT NULL, summary TEXT, error_category TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT, event_key TEXT);
        CREATE TABLE IF NOT EXISTS trace_blocks(
            anchor TEXT PRIMARY KEY REFERENCES trace_operations(operation_id) ON DELETE CASCADE,
            payload BLOB NOT NULL, digest BLOB NOT NULL, archived_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS trace_parent ON trace_operations(parent_operation_id);
        CREATE INDEX IF NOT EXISTS trace_tree ON trace_operations(trace_id);
        CREATE INDEX IF NOT EXISTS trace_task ON trace_operations(task_id,attempt_id);
        CREATE INDEX IF NOT EXISTS trace_receipt ON trace_operations(kind,receipt);
    ''')
    # Existing development databases predate the descriptive operation columns.
    trace_columns = {row['name'] for row in db.execute('PRAGMA table_info(traces)')}
    if 'parent_trace_id' not in trace_columns:
        db.execute('ALTER TABLE traces ADD COLUMN parent_trace_id TEXT')
    columns = {row['name'] for row in db.execute('PRAGMA table_info(trace_operations)')}
    if 'summary' not in columns:
        db.execute('ALTER TABLE trace_operations ADD COLUMN summary TEXT')
    if 'error_category' not in columns:
        db.execute('ALTER TABLE trace_operations ADD COLUMN error_category TEXT')
    if 'finished_at' not in columns:
        db.execute('ALTER TABLE trace_operations ADD COLUMN finished_at TEXT')
    if 'event_key' not in columns:
        db.execute('ALTER TABLE trace_operations ADD COLUMN event_key TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS trace_event_key ON trace_operations(trace_id,kind,event_key)')
    db.executescript('''
        DROP TRIGGER IF EXISTS trace_agent_tools;
        CREATE TRIGGER IF NOT EXISTS trace_request_done AFTER UPDATE OF status ON conversation_decisions BEGIN
            UPDATE trace_operations SET status=new.status WHERE kind='request'
              AND trace_id=(SELECT trace_id FROM traces WHERE request_id=new.request_id);
        END;
        CREATE TRIGGER IF NOT EXISTS trace_dispatch_done AFTER UPDATE OF stop_reason ON model_calls BEGIN
            UPDATE trace_operations SET status=CASE WHEN new.stop_reason IN ('completed','cancelled')
                THEN new.stop_reason ELSE 'failed' END WHERE kind='dispatch' AND receipt=new.id;
        END;
        CREATE TRIGGER trace_agent_tools AFTER INSERT ON agent_tool_audit BEGIN
            INSERT INTO trace_operations(trace_id,parent_operation_id,kind,task_id,session_id,attempt_id,status,summary,error_category)
                SELECT trace_id,operation_id,'agent_tool',task_id,session_id,attempt_id,new.status,
                       new.tool,new.reason FROM trace_operations
                WHERE kind='dispatch' AND receipt=new.model_call_id
                ORDER BY rowid DESC LIMIT 1;
        END;
    ''')


def initialize_runtime(db):
    # Bind once at insert. Late updates (especially delivery) must never follow a newer turn.
    for table, kind, parent, reference in (
        ('model_calls', 'model', 'run', 'new.task_id'),
        ('tool_calls', 'tool', 'model', 'new.model_call_id'),
        ('artifacts', 'artifact', 'run', 'new.task_id'),
        ('delivery_attempts', 'delivery', 'artifact', 'new.artifact_id'),
    ):
        session = 'p.session_id' if kind == 'delivery' else 'new.session_id'
        condition = ('p.trace_id=(SELECT trace_id FROM trace_tasks WHERE task_id=new.task_id)'
                     if parent == 'run' else '1')
        db.executescript(f'''
            CREATE TRIGGER IF NOT EXISTS trace_{kind}_insert AFTER INSERT ON runtime_{table} BEGIN
                INSERT INTO trace_operations(trace_id,parent_operation_id,kind,receipt,task_id,session_id,attempt_id,status)
                    SELECT p.trace_id,p.operation_id,'{kind}',new.id,new.task_id,{session},s.attempt_id,new.status
                    FROM trace_operations p LEFT JOIN runtime_sessions s ON s.id={session}
                    WHERE p.kind='{parent}' AND p.receipt={reference} AND p.task_id=new.task_id AND {condition}
                    ORDER BY p.rowid DESC LIMIT 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trace_{kind}_update AFTER UPDATE OF status ON runtime_{table} BEGIN
                UPDATE trace_operations SET status=new.status,finished_at=CASE WHEN new.status IN ('completed','failed','cancelled','sent','unknown','ready','blocked') THEN CURRENT_TIMESTAMP ELSE finished_at END
                    WHERE kind='{kind}' AND receipt=new.id AND task_id=new.task_id;
            END;
        ''')
    db.executescript('''
        CREATE TRIGGER IF NOT EXISTS trace_runtime_failure AFTER UPDATE OF status ON runtime_tasks
        WHEN new.status IN ('failed','blocked','context_limit','iteration_limit') AND old.status != new.status BEGIN
            INSERT INTO bad_case_observations(trace_id,task_id,source,category,actual_summary,evidence_json,dedupe_key,status,created_at)
            SELECT trace_id,new.id,'runtime','execution_failure','Runtime 任务未成功完成',
                   json_object('status',new.status),'runtime:' || new.id || ':' || new.status,'observed',CURRENT_TIMESTAMP
            FROM trace_tasks WHERE task_id=new.id;
        END;
        CREATE TRIGGER IF NOT EXISTS trace_run_status AFTER UPDATE OF status ON runtime_tasks BEGIN
            UPDATE trace_operations SET status=new.status WHERE kind='run' AND task_id=new.id
                AND trace_id=(SELECT trace_id FROM trace_tasks WHERE task_id=new.id);
        END;
        CREATE TRIGGER IF NOT EXISTS trace_runtime_event AFTER INSERT ON runtime_events BEGIN
            INSERT INTO trace_operations(trace_id,parent_operation_id,kind,receipt,task_id,session_id,attempt_id,status,summary,error_category)
                SELECT trace_id,operation_id,'runtime_event',new.id,new.task_id,new.session_id,s.attempt_id,
                       CASE WHEN new.type LIKE '%failed%' OR new.type LIKE '%error%' THEN 'failed' ELSE 'recorded' END,
                       new.type,CASE WHEN new.type LIKE '%failed%' OR new.type LIKE '%error%' THEN new.type ELSE NULL END
                FROM trace_operations p LEFT JOIN runtime_sessions s ON s.id=new.session_id
                WHERE p.kind='run' AND p.task_id=new.task_id
                  AND p.trace_id=(SELECT trace_id FROM trace_tasks WHERE task_id=new.task_id)
                ORDER BY p.rowid DESC LIMIT 1;
        END;
        CREATE TRIGGER IF NOT EXISTS trace_mcp_failure_observation AFTER INSERT ON runtime_events
        WHEN new.type IN ('mcp_tool_call_failed','mcp_schema_changed') BEGIN
            INSERT INTO bad_case_observations(trace_id,task_id,session_id,source,category,actual_summary,evidence_json,dedupe_key,status,created_at)
            SELECT trace_id,new.task_id,new.session_id,'mcp','mcp_failure',
                   'MCP 运行事件失败或工具快照变化',json_object('event_type',new.type,'event_id',new.id),
                   'mcp-event:' || new.id,'observed',CURRENT_TIMESTAMP
            FROM trace_tasks WHERE task_id=new.task_id;
        END;
    ''')


def start(db, request_id, entry, session_id=None, *, status='running', parent_trace_id=None):
    trace_id = uuid4().hex
    if parent_trace_id and not db.execute('SELECT 1 FROM traces WHERE trace_id=?', (parent_trace_id,)).fetchone():
        parent_trace_id = None
    if db.execute('INSERT INTO traces(trace_id,request_id,entry,session_id,parent_trace_id) VALUES (?,?,?,?,?) '
                  'ON CONFLICT(request_id) DO NOTHING', (trace_id, request_id, entry, session_id, parent_trace_id)).rowcount:
        db.execute("INSERT INTO trace_operations(trace_id,kind,status) VALUES (?,'request',?)", (trace_id, status))
        return trace_id
    return db.execute('SELECT trace_id FROM traces WHERE request_id=?', (request_id,)).fetchone()[0]


def record_schedule(db, plan_id, action, fields):
    """Persist the receipt in the plan transaction, excluding user content."""
    label = {'create':'创建', 'update':'修改', 'pause':'暂停', 'resume':'恢复', 'cancel':'取消',
             'run':'提交运行', 'retry':'重新投递'}[action]
    trace_id = current_trace_id() or start(db, f'schedule-{uuid4().hex}', 'scheduler', status='completed')
    db.execute("""INSERT INTO trace_operations(trace_id,kind,receipt,status,summary,finished_at)
                  VALUES (?,?,?,'completed',?,CURRENT_TIMESTAMP)""",
               (trace_id, f'schedule_{action}', json.dumps({'plan_id': plan_id, 'fields': sorted(fields)}),
                f"定时任务 #{plan_id} · {label}"))


def _resolve(db, entry):
    trace = _current.get()
    if trace and db.execute('SELECT 1 FROM traces WHERE trace_id=?', (trace,)).fetchone():
        return trace
    return start(db, uuid4().hex, entry, status='accepted')


def bind_task(db, task_id, entry):
    # A task is bound exactly once. Follow-ups and retries stay on the original
    # business trace; a new request gets a task_link operation instead of
    # replacing ownership or losing the request's own trace.
    current = _resolve(db, entry)
    existing = db.execute('SELECT trace_id FROM trace_tasks WHERE task_id=?', (task_id,)).fetchone()
    if existing is None:
        trace = current
        db.execute('INSERT INTO trace_tasks(task_id,trace_id) VALUES (?,?)', (task_id, trace))
        db.execute('''INSERT INTO trace_operations(trace_id,parent_operation_id,kind,receipt,task_id,status)
            SELECT trace_id,operation_id,'run',?,?,'running' FROM trace_operations
            WHERE trace_id=? AND kind='request' ''', (task_id, task_id, trace))
        return trace
    trace = existing['trace_id']
    if trace != current:
        linked = db.execute("SELECT 1 FROM trace_operations WHERE trace_id=? AND task_id=? AND kind='task_link'",
                            (current, task_id)).fetchone()
        if linked is None:
            db.execute('''INSERT INTO trace_operations(trace_id,parent_operation_id,kind,task_id,status)
                          SELECT ?,operation_id,'task_link',?,'accepted' FROM trace_operations
                          WHERE trace_id=? AND kind='request' ORDER BY rowid DESC LIMIT 1''',
                       (current, task_id, current))
    return trace


def record_dispatch(db, call_id, kind, automatic):
    trace = _resolve(db, 'scheduler' if automatic else kind)
    db.execute('''INSERT INTO trace_operations(trace_id,parent_operation_id,kind,receipt,status)
        SELECT trace_id,operation_id,'dispatch',?,'started' FROM trace_operations
        WHERE trace_id=? AND kind='request' ''', (call_id, trace))


class BadCaseIntake:
    """Record immutable facts; classification and RSI remain separate decisions."""
    def __init__(self, store):
        self.store = store

    def record_observation(self, *, source, summary, trace_id=None, request_id=None, task_id=None,
                           session_id=None, category='unknown', expected=None, evidence=None, dedupe_key=None):
        with self.store.session() as db:
            if dedupe_key:
                existing = db.execute('SELECT id FROM bad_case_observations WHERE dedupe_key=?', (dedupe_key,)).fetchone()
                if existing:
                    return existing['id']
            return db.execute("""INSERT INTO bad_case_observations
                (trace_id,request_id,task_id,session_id,source,category,actual_summary,expected_summary,evidence_json,dedupe_key,status,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP) RETURNING id""",
                (trace_id, request_id, task_id, session_id, _safe_summary(source), _safe_summary(category),
                 _safe_summary(summary), _safe_summary(expected), _bounded_json(evidence),
                 dedupe_key, 'observed')).fetchone()['id']

    def suggest_classification(self, observation_id, *, suggestion, evidence=None):
        if not isinstance(suggestion, dict) or not suggestion:
            raise ValueError('classification suggestion must be an object')
        with self.store.session() as db:
            if db.execute('SELECT 1 FROM bad_case_observations WHERE id=?', (observation_id,)).fetchone() is None:
                raise KeyError(observation_id)
            review_id = db.execute('''INSERT INTO bad_case_reviews(observation_id,suggestion_json,evidence_json,created_at)
                                      VALUES (?,?,?,?) RETURNING id''',
                                   (observation_id, _bounded_json(suggestion),
                                    _bounded_json(evidence), _now())).fetchone()[0]
            return review_id

    def list_observations(self, *, status=None, limit=100):
        with self.store.session() as db:
            query = 'SELECT * FROM bad_case_observations'; args = []
            if status:
                query += ' WHERE status=?'; args.append(status)
            query += ' ORDER BY id DESC LIMIT ?'; args.append(limit)
            return [dict(row) for row in db.execute(query, args)]


class BadCaseRegistry:
    _transitions = {
        'accepted': {'regression_candidate', 'in_fix', 'withdrawn'},
        'regression_candidate': {'regression', 'accepted', 'withdrawn'},
        'regression': {'in_fix', 'withdrawn'},
        'in_fix': {'fixed', 'withdrawn'},
        'fixed': {'verified', 'in_fix'},
        'verified': {'reopened'},
        'reopened': {'in_fix', 'withdrawn'},
    }

    def __init__(self, store):
        self.store = store

    def review(self, review_id, *, decision, reviewer, rationale, evidence=None):
        if decision not in {'accepted', 'rejected', 'needs_evidence'}:
            raise ValueError('invalid review decision')
        if not rationale.strip():
            raise ValueError('review rationale is required')
        with self.store.session() as db:
            row = db.execute('SELECT * FROM bad_case_reviews WHERE id=?', (review_id,)).fetchone()
            if row is None:
                raise KeyError(review_id)
            db.execute('''UPDATE bad_case_reviews SET reviewer=?,decision=?,rationale=?,evidence_json=? WHERE id=?''',
                       (_safe_summary(reviewer) or 'reviewer', decision, _safe_summary(rationale),
                        _bounded_json(evidence), review_id))
            if decision == 'rejected':
                db.execute("UPDATE bad_case_observations SET status='rejected' WHERE id=? AND status='observed'", (row['observation_id'],))
            elif decision == 'needs_evidence':
                db.execute("UPDATE bad_case_observations SET status='needs_evidence' WHERE id=? AND status='observed'", (row['observation_id'],))
            else:
                db.execute("UPDATE bad_case_observations SET status='classified' WHERE id=? AND status='observed'", (row['observation_id'],))
            return dict(db.execute('SELECT * FROM bad_case_reviews WHERE id=?', (review_id,)).fetchone())

    def accept(self, observation_id, *, case_key, category, expected=None, actor='reviewer'):
        with self.store.session() as db:
            observation = db.execute('SELECT * FROM bad_case_observations WHERE id=?', (observation_id,)).fetchone()
            if observation is None:
                raise KeyError(observation_id)
            if observation['status'] in {'rejected', 'withdrawn'}:
                raise ValueError('不可从已拒绝或撤回的观察创建 Bad Case')
            now = _now()
            case_id = db.execute("""INSERT INTO bad_cases(case_key,category,expected_summary,created_at,updated_at)
                VALUES (?,?,?,?,?) ON CONFLICT(case_key) DO UPDATE SET category=excluded.category,
                expected_summary=coalesce(excluded.expected_summary,bad_cases.expected_summary),updated_at=excluded.updated_at
                RETURNING id""", (case_key, category, expected, now, now)).fetchone()[0]
            db.execute('INSERT OR IGNORE INTO bad_case_occurrences(case_id,observation_id) VALUES (?,?)', (case_id, observation_id))
            db.execute("UPDATE bad_case_observations SET status='accepted' WHERE id=?", (observation_id,))
            self._audit(db, case_id, None, 'accepted', actor, 'observation accepted', {'observation_id': observation_id})
            return case_id

    def transition(self, case_id, status, *, actor='reviewer', reason='', evidence=None):
        # ``verified`` is a release-gate result, never a manual label.  The
        # only writer allowed to produce it is record_replay(), after the fix
        # repair and required lanes have been checked in one transaction.
        if status == 'verified':
            raise ValueError('verified 必须由回归发布门禁在完整回放后登记')
        with self.store.session() as db:
            row = db.execute('SELECT status FROM bad_cases WHERE id=?', (case_id,)).fetchone()
            if row is None:
                raise KeyError(case_id)
            current = row['status']
            if status not in self._transitions.get(current, set()):
                raise ValueError(f'不允许的 Bad Case 状态迁移: {current} -> {status}')
            if status in {'regression', 'fixed', 'verified'} and not reason.strip():
                raise ValueError('该状态迁移必须提供依据')
            now = _now()
            db.execute('UPDATE bad_cases SET status=?,updated_at=? WHERE id=?', (status, now, case_id))
            self._audit(db, case_id, current, status, actor, reason or 'status transition', evidence or {})
            return dict(db.execute('SELECT * FROM bad_cases WHERE id=?', (case_id,)).fetchone())

    def _audit(self, db, case_id, old, new, actor, reason, evidence):
        db.execute('''INSERT INTO bad_case_transitions(case_id,from_status,to_status,actor,reason,evidence_json,created_at)
                      VALUES (?,?,?,?,?,?,?)''',
                   (case_id, old, new, _safe_summary(actor) or 'unknown', _safe_summary(reason) or 'unspecified',
                    _bounded_json(evidence), _now()))

    def add_occurrence(self, case_id, observation_id, *, actor='system', reason='复发'):
        with self.store.session() as db:
            case = db.execute('SELECT status FROM bad_cases WHERE id=?', (case_id,)).fetchone()
            observation = db.execute('SELECT status FROM bad_case_observations WHERE id=?', (observation_id,)).fetchone()
            if case is None or observation is None:
                raise KeyError(case_id if case is None else observation_id)
            db.execute('INSERT OR IGNORE INTO bad_case_occurrences(case_id,observation_id) VALUES (?,?)',
                       (case_id, observation_id))
            if case['status'] == 'verified':
                now = _now()
                db.execute("UPDATE bad_cases SET status='reopened',updated_at=? WHERE id=?", (now, case_id))
                self._audit(db, case_id, 'verified', 'reopened', actor, reason, {'observation_id': observation_id})
            return dict(db.execute('SELECT * FROM bad_cases WHERE id=?', (case_id,)).fetchone())

    def register_regression(self, case_id, *, input_fixture, expected_summary, dependency_snapshot=None, actor='reviewer'):
        with self.store.session() as db:
            case = db.execute('SELECT status FROM bad_cases WHERE id=?', (case_id,)).fetchone()
            if case is None: raise KeyError(case_id)
            if case['status'] not in {'accepted', 'regression_candidate'}:
                raise ValueError('只有已接受案例才能晋级回归候选')
            now = _now()
            db.execute('''INSERT INTO regression_cases(case_id,input_fixture,expected_summary,dependency_snapshot,status,created_at,updated_at)
                          VALUES (?,?,?,?,?,?,?) ON CONFLICT(case_id) DO UPDATE SET input_fixture=excluded.input_fixture,
                          expected_summary=excluded.expected_summary,dependency_snapshot=excluded.dependency_snapshot,updated_at=excluded.updated_at''',
                       (case_id, _safe_summary(input_fixture), _safe_summary(expected_summary),
                        _bounded_json(dependency_snapshot), 'candidate', now, now))
            if case['status'] == 'accepted':
                db.execute("UPDATE bad_cases SET status='regression_candidate',updated_at=? WHERE id=?", (now, case_id))
                self._audit(db, case_id, 'accepted', 'regression_candidate', actor, '回归输入和预期已补齐', {})
            return dict(db.execute('SELECT * FROM regression_cases WHERE case_id=?', (case_id,)).fetchone())

    def link_repair(self, case_id, repair_id, *, role='fix', actor='rsi'):
        if role not in {'diagnosis', 'fix', 'verification'}:
            raise ValueError('invalid repair role')
        with self.store.session() as db:
            case = db.execute('SELECT status FROM bad_cases WHERE id=?', (case_id,)).fetchone()
            repair = db.execute('SELECT id,kind,status FROM repair_runs WHERE id=?', (repair_id,)).fetchone()
            if case is None or repair is None:
                raise KeyError(case_id if case is None else repair_id)
            if case['status'] not in {'regression', 'in_fix', 'fixed', 'verified', 'reopened'}:
                raise ValueError('Bad Case must be accepted as a regression before linking RSI repair')
            db.execute('INSERT OR IGNORE INTO bad_case_repairs(case_id,repair_id,role,created_at) VALUES (?,?,?,?)',
                       (case_id, repair_id, role, _now()))
            self._audit(db, case_id, case['status'], case['status'], actor,
                        '关联 RSI repair run', {'repair_id': repair_id, 'role': role, 'repair_kind': repair['kind']})
            return dict(repair) | {'case_id': case_id, 'role': role}

    def list_repairs(self, case_id):
        with self.store.session() as db:
            return [dict(row) for row in db.execute(
                '''SELECT r.*,b.role,b.created_at AS linked_at FROM repair_runs r
                   JOIN bad_case_repairs b ON b.repair_id=r.id WHERE b.case_id=? ORDER BY r.id DESC''', (case_id,))]

    def record_replay(self, case_id, *, lane, status, version, evidence=None, actor='release-gate'):
        """Record replay evidence; only required passing lanes may verify a case."""
        if lane not in {'original', 'adjacent', 'holdout', 'reverse'}:
            raise ValueError('invalid regression lane')
        if status not in {'passed', 'failed', 'blocked'}:
            raise ValueError('invalid replay status')
        if not isinstance(version, str) or not version.strip():
            raise ValueError('replay version is required')
        with self.store.session() as db:
            case = db.execute('SELECT status FROM bad_cases WHERE id=?', (case_id,)).fetchone()
            regression = db.execute('SELECT * FROM regression_cases WHERE case_id=?', (case_id,)).fetchone()
            if case is None or regression is None:
                raise KeyError(case_id)
            payload = evidence if isinstance(evidence, dict) else {}
            db.execute("""INSERT INTO regression_case_runs(case_id,lane,status,version,evidence_json,created_at)
                          VALUES (?,?,?,?,?,?)""",
                       (case_id, lane, status, _safe_summary(version),
                        _bounded_json(payload, limit=4000), _now()))
            if status == 'passed':
                passed = {row['lane'] for row in db.execute(
                    "SELECT lane FROM regression_case_runs WHERE case_id=? AND status='passed'", (case_id,))}
                required = {'original', 'holdout', 'reverse'}
                linked_fix = db.execute("SELECT 1 FROM bad_case_repairs WHERE case_id=? AND role='fix' LIMIT 1", (case_id,)).fetchone()
                if required <= passed and case['status'] == 'fixed' and linked_fix is None:
                    raise ValueError('verified 前必须关联至少一个 RSI fix repair run')
                if required <= passed and case['status'] == 'fixed':
                    now = _now()
                    db.execute("UPDATE bad_cases SET status='verified',updated_at=? WHERE id=?", (now, case_id))
                    db.execute("UPDATE regression_cases SET status='verified',updated_at=? WHERE case_id=?", (now, case_id))
                    self._audit(db, case_id, 'fixed', 'verified', actor,
                                '原案例、留出案例和反向条件均通过发布门禁',
                                {'lanes': sorted(passed), 'version': _safe_summary(version)})
            return dict(db.execute('SELECT * FROM regression_cases WHERE case_id=?', (case_id,)).fetchone())

    def run_replay(self, case_id, *, version, runner, lanes=('original', 'adjacent', 'holdout', 'reverse'), actor='release-gate'):
        """Execute a supplied, isolated regression runner and persist every lane.

        The registry owns the evidence boundary, not the execution policy: ``runner``
        receives one lane and the frozen regression row, and may call the existing
        Runtime/Pi replay machinery. It must return ``True``/``False`` or a mapping
        with ``status`` and optional ``evidence``. A runner exception is recorded as
        ``blocked`` and is then re-raised; it never turns into a pass.
        """
        if not isinstance(version, str) or not version.strip():
            raise ValueError('replay version is required')
        if not callable(runner):
            raise TypeError('replay runner must be callable')
        allowed = {'original', 'adjacent', 'holdout', 'reverse'}
        lanes = tuple(lanes)
        if not lanes or any(lane not in allowed for lane in lanes) or len(set(lanes)) != len(lanes):
            raise ValueError('invalid or duplicate regression lanes')
        with self.store.session() as db:
            regression = db.execute('SELECT * FROM regression_cases WHERE case_id=?', (case_id,)).fetchone()
            if regression is None:
                raise KeyError(case_id)
            frozen = dict(regression)
        results = []
        for lane in lanes:
            try:
                outcome = runner(lane, frozen)
                if isinstance(outcome, bool):
                    status, evidence = ('passed' if outcome else 'failed'), {}
                elif isinstance(outcome, dict):
                    status = outcome.get('status')
                    evidence = outcome.get('evidence') or {}
                else:
                    raise TypeError('replay runner must return bool or mapping')
                if status not in {'passed', 'failed', 'blocked'}:
                    raise ValueError('replay runner returned invalid status')
            except BaseException as error:
                self.record_replay(case_id, lane=lane, status='blocked', version=version,
                                   evidence={'error_type': type(error).__name__, 'error': _safe_summary(str(error))},
                                   actor=actor)
                raise
            results.append(self.record_replay(case_id, lane=lane, status=status, version=version,
                                              evidence=evidence, actor=actor))
            if status != 'passed':
                break
        return {'case_id': case_id, 'version': version, 'runs': results}

    def replay_runs(self, case_id, limit=100):
        with self.store.session() as db:
            return [dict(row) for row in db.execute(
                'SELECT * FROM regression_case_runs WHERE case_id=? ORDER BY id DESC LIMIT ?', (case_id, limit))]

    def list_cases(self, limit=100):
        with self.store.session() as db:
            return [dict(row) for row in db.execute('SELECT * FROM bad_cases ORDER BY id DESC LIMIT ?', (limit,))]


class TraceStore:
    def __init__(self, store):
        self.store = store

    def start(self, request_id, entry, session_id=None, *, parent_trace_id=None):
        with self.store.session() as db:
            return start(db, request_id, entry, session_id, parent_trace_id=parent_trace_id)

    def get_or_start(self, *, request_id, entry, task_id=None, session_id=None, metadata=None):
        with self.store.session() as db:
            row = db.execute("SELECT trace_id FROM traces WHERE request_id=?", (request_id,)).fetchone()
            return row["trace_id"] if row else start(db, request_id, entry, session_id)

    def operation(self, trace_id, *, kind, status="started", parent_operation_id=None,
                  receipt=None, task_id=None, session_id=None, attempt_id=None,
                  summary=None, error_category=None, event_key=None):
        with self.store.session() as db:
            if db.execute('SELECT 1 FROM traces WHERE trace_id=?', (trace_id,)).fetchone() is None:
                raise KeyError(trace_id)
            if parent_operation_id:
                parent = db.execute(
                    'SELECT trace_id FROM trace_operations WHERE operation_id=?',
                    (parent_operation_id,),
                ).fetchone()
                if parent is None or parent['trace_id'] != trace_id:
                    raise ValueError('parent operation must belong to the same trace')
            if event_key is not None:
                existing = db.execute(
                    'SELECT operation_id FROM trace_operations WHERE trace_id=? AND kind=? AND event_key=? ORDER BY rowid DESC LIMIT 1',
                    (trace_id, kind, str(event_key))).fetchone()
                if existing is not None:
                    db.execute("""UPDATE trace_operations
                        SET status=?,summary=coalesce(?,summary),error_category=coalesce(?,error_category),
                            task_id=coalesce(?,task_id),session_id=coalesce(?,session_id),attempt_id=coalesce(?,attempt_id),
                            finished_at=CASE WHEN ? IN ('completed','failed','cancelled','denied','unknown','blocked')
                                THEN coalesce(finished_at, CURRENT_TIMESTAMP) ELSE finished_at END
                        WHERE operation_id=?""",
                        (status, _safe_summary(summary), _safe_summary(error_category), task_id, session_id,
                         attempt_id, status, existing['operation_id']))
                    return existing['operation_id']
            return db.execute("""INSERT INTO trace_operations(
                    trace_id,parent_operation_id,kind,receipt,task_id,session_id,attempt_id,
                    status,summary,error_category,event_key)
                VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING operation_id""",
                (trace_id, parent_operation_id, kind, receipt, task_id, session_id, attempt_id,
                 status, _safe_summary(summary), _safe_summary(error_category),
                 str(event_key) if event_key is not None else None)).fetchone()[0]

    def record_progress_event(self, trace_id, event, *, task_id=None, session_id=None, attempt_id=None):
        """Normalize a Pi progress event into the shared Agent Loop Trace.

        Every AgentExecutionService caller uses this entry point. Business
        repositories keep their own presentation indexes, but Trace remains
        the single control-plane record of execution progress.
        """
        if not trace_id or not isinstance(event, dict):
            return None
        event_type = str(event.get('type') or '')
        status = event.get('status')
        tool = event.get('name') or event.get('tool') or event.get('toolName') or '工具'
        if event_type in {'tool', 'tool_execution_start', 'called', '检查中'}:
            operation_status = ('failed' if status in {'failed', '未完成', '拒绝'} or event.get('isError')
                                else ('completed' if status in {'completed', '完成'} else 'running'))
            kind = 'agent_tool'
            call_id = event.get('call_id') or event.get('toolCallId') or event.get('id')
            event_key = f'tool:{call_id}' if call_id else None
            summary = f'{tool} · {status or event_type}'
            error_category = event.get('reason') if operation_status == 'failed' else None
        elif event_type in {'tool_execution_end', 'completed', '完成'}:
            operation_status = 'failed' if event.get('isError') or status in {'failed', '未完成'} else 'completed'
            kind = 'agent_tool'
            call_id = event.get('call_id') or event.get('toolCallId') or event.get('id')
            event_key = f'tool:{call_id}' if call_id else None
            summary = f'{tool} · {status or event_type}'
            error_category = event.get('reason') if operation_status == 'failed' else None
        elif event_type == 'retry':
            operation_status = 'retrying'
            kind = 'model_call'
            model_call_id = event.get('model_call_id') or event.get('modelCallId')
            event_key = f'model-retry:{model_call_id}' if model_call_id else f'model-retry:{_now()}'
            summary = f'模型重试 · {event.get("reason") or "临时失败"}'
            error_category = event.get('reason')
        elif event_type == 'preparation':
            operation_status = 'failed' if status == '准备失败' else ('completed' if status == '已就绪' else 'running')
            kind = 'runtime_preparation'
            event_key = f'preparation:{event.get("name") or "runtime"}'
            summary = f'{event.get("name") or "运行环境"} · {status or event_type}'
            error_category = event.get('reason') if operation_status == 'failed' else None
        else:
            return None
        parent_operation_id = None
        with self.store.session() as db:
            parent = db.execute("""SELECT operation_id FROM trace_operations
                WHERE trace_id=? AND kind IN ('conversation_run','run')
                  AND status IN ('running','started','retrying')
                ORDER BY CASE kind WHEN 'conversation_run' THEN 0 ELSE 1 END, rowid DESC LIMIT 1""",
                (trace_id,)).fetchone()
            if parent:
                parent_operation_id = parent['operation_id']
        return self.operation(trace_id, kind=kind, status=operation_status,
                              parent_operation_id=parent_operation_id, task_id=task_id,
                              session_id=session_id, attempt_id=attempt_id,
                              summary=summary, error_category=error_category,
                              event_key=event_key)

    def finish_operation(self, operation_id, *, status, summary=None, error_category=None):
        with self.store.session() as db:
            db.execute("UPDATE trace_operations SET status=?,summary=coalesce(?,summary),error_category=coalesce(?,error_category),finished_at=? WHERE operation_id=?",
                       (status, _safe_summary(summary), error_category, _now(), operation_id))

    def task_timeline(self, task_id):
        # Keep diagnostic payloads in the full trace, not the workbench timeline.
        with self.store.session() as db:
            rows = db.execute("""SELECT kind,status,error_category,
                       strftime('%Y-%m-%dT%H:%M:%SZ',finished_at) AS finished_at,
                       strftime('%Y-%m-%dT%H:%M:%SZ',created_at) AS created_at
                FROM trace_operations WHERE task_id=?
                AND (kind!='runtime_event' OR status IN ('failed','denied','blocked','unknown')
                     OR error_category IS NOT NULL)
                ORDER BY rowid DESC LIMIT 100""", (task_id,)).fetchall()
            return [dict(row) for row in reversed(rows)]

    def by_request(self, request_id):
        return self.lookup(request_id, None)

    def lookup(self, request_id, task_id, attempt_id=None):
        with self.store.session() as db:
            if request_id is not None:
                rows = db.execute('SELECT * FROM traces WHERE request_id=?', (request_id,))
            else:
                # A task remains discoverable while admission is pending and
                # before it has produced a child operation.
                rows = db.execute('''SELECT * FROM traces WHERE trace_id IN (
                    SELECT trace_id FROM trace_tasks WHERE task_id=?
                    UNION
                    SELECT trace_id FROM trace_operations
                    WHERE task_id=? AND (? IS NULL OR attempt_id=?))
                    ORDER BY rowid DESC''', (task_id, task_id, attempt_id, attempt_id))
            return [dict(row) for row in rows]

    def find(self, trace_id):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM traces WHERE trace_id=?', (trace_id,)).fetchone()
            if not row:
                raise KeyError(trace_id)
            operations = []
            for op in db.execute("""SELECT o.*,b.payload,b.digest FROM trace_operations o
                    LEFT JOIN trace_blocks b ON b.anchor=o.operation_id WHERE o.trace_id=? ORDER BY o.rowid""",
                    (trace_id,)):
                item = dict(op)
                payload, digest = item.pop('payload'), item.pop('digest')
                operations.append(item)
                if payload is not None:
                    operations.extend(unpack(item, payload, digest))
            return dict(row, operations=operations)

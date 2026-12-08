from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore


def test_runtime_attempt_is_a_persistent_auditable_object(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('第一次执行')
    first_session = runtime.create_session(task_id)
    second = runtime.create_attempt(task_id, reason='重新执行')
    second_session = runtime.create_session(task_id, attempt=second['number'])

    assert first_session != second_session
    assert [item['number'] for item in runtime.attempts(task_id)] == [1, 2]
    assert runtime.session(second_session)['attempt_id'] == second['id']
    assert runtime.events(task_id)[-1]['detail']['attempt_id'] == second['id']


def test_retry_returns_the_new_attempt_bound_to_its_session(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id, original_session = runtime.create_submission('原任务', '请求', system_messages=lambda _: ())
    runtime.finish(task_id, original_session, 'failed', reason='model_timeout')

    origin = runtime.session(original_session)['attempt_id']
    retry_session, retry_attempt, _ = runtime.create_retry(task_id, require_authorized=False,
                                                           expected_attempt_id=origin)

    original, retry = runtime.attempts(task_id)
    assert retry_attempt == retry['id'] == runtime.session(retry_session)['attempt_id']
    assert retry_attempt != original['id']


def test_runtime_attempts_are_added_when_opening_an_older_runtime_database(tmp_path):
    database = tmp_path / 'old.sqlite3'
    store = Store(database)
    with store.session() as db:
        db.executescript('''
            CREATE TABLE runtime_tasks (
                id INTEGER PRIMARY KEY, goal TEXT NOT NULL, mode TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running', skill_version TEXT,
                tool_calls INTEGER NOT NULL DEFAULT 0, tool_call_limit INTEGER,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE runtime_sessions (
                id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
                role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
        ''')
        db.execute("INSERT INTO runtime_tasks VALUES (1,'旧任务','interactive','running',NULL,0,NULL,'a','a')")
        db.execute("INSERT INTO runtime_sessions VALUES (2,1,1,'executor','running','a','a')")

    runtime = RuntimeStore(Store(database))
    attempt = runtime.attempts(1)
    assert len(attempt) == 1
    with runtime.store.session() as db:
        columns = {row['name'] for row in db.execute('PRAGMA table_info(runtime_tasks)')}
    assert 'skill_scope' in columns
    assert runtime.session(2)['attempt_id'] == attempt[0]['id']


def test_legacy_runtime_backfills_skill_version_from_existing_task(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    for skill_version in ('weekly-v1', None):
        task = runtime.create_task('旧任务', skill_version=skill_version)
        session = runtime.create_session(task)
        runtime.complete_reply(task, session, '旧产物', turn_detail={})
    with store.session() as db:
        db.execute('ALTER TABLE runtime_attempts DROP COLUMN skill_version')
        db.execute('ALTER TABLE runtime_artifacts DROP COLUMN skill_version')

    reopened = RuntimeStore(store)
    for task, skill_version in ((1, 'weekly-v1'), (2, None)):
        attempt, = reopened.attempts(task)
        artifact, = reopened.artifacts(task)
        assert reopened.task(task)['skill_version'] == attempt['skill_version'] == artifact['skill_version'] == skill_version
        assert artifact['attempt_id'] == attempt['id']
        assert reopened.read_artifact(task, artifact['id'])['content'] == '旧产物'

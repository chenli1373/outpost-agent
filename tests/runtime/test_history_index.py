from contextlib import contextmanager
import json
import sqlite3

import pytest

from personal_ai.domain.session import Message
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.persistence.repositories import history_index


def make_history(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('研究架构', '研究Python架构', system_messages=lambda _: (),
                                             observation_scope='alpha', project_key='甲')
    runtime.append_message(session, Message('assistant', '采用FastAPI实现接口'))
    return runtime, task, session


def cached_rows(runtime):
    with runtime.store.session() as db:
        return [dict(row) for row in db.execute('SELECT * FROM runtime_history_index ORDER BY task_id')]


def test_index_persists_metadata_and_hashed_terms_and_reuses_it_without_reading_messages(tmp_path, monkeypatch):
    runtime, task, session = make_history(tmp_path)
    result, = runtime.interactive_history_index('Python', observation_scope='alpha')
    cache, = cached_rows(runtime)
    assert cache['state'] == 'ready' and cache['version'] == history_index.INDEX_VERSION
    assert 'FastAPI' not in cache['term_hashes'] and 'Python' not in cache['term_hashes']
    assert '采用FastAPI实现接口' not in cache['summary']
    assert result['summary_digest'] and result['index_state'] == 'ready'
    reopened = RuntimeStore(Store(runtime.store.path))
    original_session = reopened.store.session

    @contextmanager
    def reject_message_reads():
        with original_session() as db:
            db.set_authorizer(lambda action, table, *rest: sqlite3.SQLITE_DENY
                              if action == sqlite3.SQLITE_READ and table == 'runtime_messages'
                              else sqlite3.SQLITE_OK)
            yield db

    monkeypatch.setattr(reopened.store, 'session', reject_message_reads)
    reused, = reopened.interactive_history_index('FastAPI', observation_scope='alpha')
    assert reused['task_id'] == task and reused['session_ids'] == [session]
    assert reused['message_count'] == 2 and reused['match_terms'] == ['fastapi']
    assert reused['summary_digest'] == result['summary_digest']


def test_append_invalidates_cache_and_rebuilds_without_changing_original_task(tmp_path):
    runtime, task, session = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    runtime.append_message(session, Message('user', '再研究Rust'))
    assert cached_rows(runtime) == []
    before = runtime.task(task)
    rebuilt, = runtime.interactive_history_index('Rust', observation_scope='alpha')
    assert rebuilt['message_count'] == 3
    assert runtime.task(task) == before
    with runtime.store.session() as db:
        db.execute("UPDATE runtime_tasks SET status='completed' WHERE id=?", (task,))
    assert runtime.interactive_history_index(observation_scope='alpha')[0]['status'] == 'completed'


def test_sensitive_change_erases_old_index_and_keeps_only_exclusion_state(tmp_path):
    runtime, task, session = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    runtime.append_message(session, Message('assistant', '使用API_KEY=private-cache-secret'))
    assert cached_rows(runtime) == []
    assert runtime.interactive_history_index(observation_scope='alpha') == []
    excluded, = cached_rows(runtime)
    assert excluded['state'] == 'excluded' and excluded['summary'] is None
    assert json.loads(excluded['term_hashes']) == []
    assert 'private-cache-secret' not in str(excluded)
    runtime.append_message(session, Message('assistant', '稍后的安全消息'))
    assert runtime.interactive_history_index(observation_scope='alpha') == []


def test_source_edits_title_and_deletion_invalidate_and_recheck_safety(tmp_path):
    runtime, task, session = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    with runtime.store.session() as db:
        number = db.execute("SELECT id FROM runtime_messages WHERE session_id=? AND role='user'", (session,)).fetchone()[0]
        db.execute('UPDATE runtime_messages SET input_text=? WHERE id=?', ('password=private-secret-value', number))
    assert not cached_rows(runtime)
    assert runtime.interactive_history_index(observation_scope='alpha') == []
    with runtime.store.session() as db:
        db.execute('DELETE FROM runtime_messages WHERE id=?', (number,))
    assert runtime.interactive_history_index(observation_scope='alpha')[0]['message_count'] == 1
    with runtime.store.session() as db:
        db.execute('UPDATE runtime_tasks SET goal=? WHERE id=?', ('Cookie: private-title-value', task))
    assert not cached_rows(runtime)
    assert runtime.interactive_history_index(observation_scope='alpha') == []


def test_index_version_change_rebuilds_and_checks_current_gate(tmp_path, monkeypatch):
    runtime, task, session = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    monkeypatch.setattr(history_index, 'INDEX_VERSION', history_index.INDEX_VERSION + 1)
    calls = []
    original = history_index.ensure_memory_safe

    def checked(key, text):
        calls.append(text)
        original(key, text)

    monkeypatch.setattr(history_index, 'ensure_memory_safe', checked)
    result, = runtime.interactive_history_index(observation_scope='alpha')
    assert calls and result['index_version'] == history_index.INDEX_VERSION


def test_build_failure_rolls_back_derived_state_and_preserves_source(tmp_path):
    runtime, task, session = make_history(tmp_path)
    before = runtime.messages(session)
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER fail_history_publication BEFORE INSERT ON runtime_history_index
                      BEGIN SELECT RAISE(ABORT, 'index-insert-failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='index-insert-failed'):
        runtime.interactive_history_index(observation_scope='alpha')
    assert not cached_rows(runtime)
    assert runtime.messages(session) == before
    with runtime.store.session() as db:
        db.execute('DROP TRIGGER fail_history_publication')
    assert runtime.interactive_history_index(observation_scope='alpha')[0]['task_id'] == task


def test_index_status_is_read_only_and_distinguishes_pending_ready_excluded_and_stale(tmp_path, monkeypatch):
    from hashlib import sha256

    runtime, task, session = make_history(tmp_path)
    digest = sha256('甲'.encode()).hexdigest()
    scope = {'observation_scope': 'alpha', 'project_digest': digest}
    assert runtime.history_index_status(**scope)['counts'] == {'pending': 1, 'ready': 0, 'excluded': 0, 'stale': 0}
    assert cached_rows(runtime) == []
    assert runtime.history_index_status(observation_scope='other', project_digest=digest)['total'] == 0
    assert runtime.history_index_status(observation_scope='alpha', project_digest='other')['total'] == 0
    runtime.interactive_history_index(**scope)
    assert runtime.history_index_status(**scope)['counts']['ready'] == 1
    runtime.append_message(session, Message('assistant', 'API_KEY=private-example'))
    assert runtime.history_index_status(**scope)['counts']['pending'] == 1
    runtime.interactive_history_index(**scope)
    assert runtime.history_index_status(**scope)['counts']['excluded'] == 1
    monkeypatch.setattr(history_index, 'INDEX_VERSION', history_index.INDEX_VERSION + 1)
    state = runtime.history_index_status(**scope)
    assert state['counts'] == {'pending': 0, 'ready': 0, 'excluded': 0, 'stale': 1}
    assert 'private-example' not in str(state)
    assert cached_rows(runtime)[0]['version'] != state['index_version']


def test_cached_history_query_does_not_take_sqlite_write_lock(tmp_path):
    runtime, task, _ = make_history(tmp_path)
    runtime.interactive_history_index('Python', observation_scope='alpha')
    locker = sqlite3.connect(runtime.store.path, timeout=0.2)
    try:
        locker.execute('BEGIN IMMEDIATE')
        result = runtime.interactive_history_index('Python', observation_scope='alpha')
        assert [item['task_id'] for item in result] == [task]
    finally:
        locker.rollback()
        locker.close()


def test_cached_task_and_index_are_read_in_one_snapshot(tmp_path, monkeypatch):
    runtime, task, _ = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    original_session = runtime.store.session
    snapshots = []

    @contextmanager
    def check_snapshot():
        with original_session() as db:
            def trace(statement):
                if statement.startswith('SELECT * FROM runtime_history_index'):
                    snapshots.append(db.in_transaction)
            db.set_trace_callback(trace)
            yield db

    monkeypatch.setattr(runtime.store, 'session', check_snapshot)
    result, = runtime.interactive_history_index(observation_scope='alpha')
    assert result['task_id'] == task
    assert snapshots == [True]


def test_recent_index_query_does_not_build_history_beyond_requested_results(tmp_path):
    runtime, oldest, _ = make_history(tmp_path)
    newest, _ = runtime.create_submission('最近任务', '读取最近记录', system_messages=lambda _: (),
                                         observation_scope='alpha', project_key='甲')
    unsafe, _ = runtime.create_submission('API_KEY=private-history-value', '敏感任务',
                                         system_messages=lambda _: (),
                                         observation_scope='alpha', project_key='甲')
    runtime.create_task('尚无消息', observation_scope='alpha', project_key='甲')
    result, = runtime.interactive_history_index(observation_scope='alpha', limit=1)
    assert result['task_id'] == newest
    cached = {row['task_id']: row for row in cached_rows(runtime)}
    assert unsafe != result['task_id']
    assert oldest not in cached


def test_keyword_query_still_ranks_older_history_above_recent_partial_match(tmp_path):
    runtime, oldest, _ = make_history(tmp_path)
    runtime.create_submission('最近Python任务', '讨论Python', system_messages=lambda _: (),
                              observation_scope='alpha', project_key='甲')
    result, = runtime.interactive_history_index('Python FastAPI', observation_scope='alpha', limit=1)
    assert result['task_id'] == oldest
    assert result['match_terms'] == ['fastapi', 'python']


def test_clear_history_index_removes_only_derived_rows_and_records_audit(tmp_path):
    runtime, task, session = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    result = runtime.clear_history_index(observation_scope='alpha', project_digest=runtime.task(task)['project_digest'],
                                         reason='rebuild')
    assert result['cleared_count'] == 1
    assert cached_rows(runtime) == []
    assert runtime.task(task)['goal'] == '研究架构'
    assert runtime.messages(session)[0].content == '研究Python架构'
    with runtime.store.session() as db:
        audit = db.execute('SELECT observation_scope,project_digest,cleared_count,reason '
                           'FROM runtime_history_index_maintenance').fetchone()
    assert tuple(audit) == ('alpha', runtime.task(task)['project_digest'], 1, 'rebuild')
    rebuilt, = runtime.interactive_history_index(observation_scope='alpha')
    assert rebuilt['task_id'] == task


def test_clear_history_index_requires_matching_scope_filters(tmp_path):
    runtime, _, _ = make_history(tmp_path)
    with pytest.raises(ValueError, match='provided together'):
        runtime.clear_history_index(observation_scope='alpha')


def test_history_index_maintenance_lists_only_scoped_audit_rows(tmp_path):
    runtime, task, _ = make_history(tmp_path)
    digest = runtime.task(task)['project_digest']
    runtime.interactive_history_index(observation_scope='alpha')
    runtime.clear_history_index(observation_scope='alpha', project_digest=digest, reason='first')
    runtime.interactive_history_index(observation_scope='alpha')
    runtime.clear_history_index(observation_scope='alpha', project_digest=digest, reason='second')
    assert [row['reason'] for row in runtime.history_index_maintenance(
        observation_scope='alpha', project_digest=digest)] == ['second', 'first']
    assert runtime.history_index_maintenance(observation_scope='other', project_digest=digest) == []


def test_clear_index_preview_and_time_boundary(tmp_path):
    runtime, task, session = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    digest = runtime.task(task)['project_digest']
    with runtime.store.session() as db:
        db.execute("UPDATE runtime_history_index SET indexed_at='2026-11-30 16:00:00'")
    options = dict(observation_scope='alpha', project_digest=digest)
    equal = runtime.clear_history_index(**options, before='2026-12-01T00:00:00+08:00', dry_run=True)
    assert equal['matched_count'] == 0
    preview = runtime.clear_history_index(**options, before='2026-12-01T00:00:00.000001+08:00', dry_run=True)
    assert preview['matched_count'] == 1 and preview['cleared_count'] == 0
    assert runtime.history_index_maintenance(**options) == []
    with runtime.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM runtime_history_index').fetchone()[0] == 1
    cleared = runtime.clear_history_index(**options, before='2026-11-30T16:00:01Z')
    assert cleared['cleared_count'] == 1
    audit, = runtime.history_index_maintenance(**options)
    assert audit['before_time'] == '2026-11-30T16:00:01+00:00'
    assert runtime.messages(session)


@pytest.mark.parametrize('before', ['yesterday', '2026-11-30', '2026-11-30T16:00:00'])
def test_clear_index_rejects_ambiguous_time_without_mutation(tmp_path, before):
    runtime, _, _ = make_history(tmp_path)
    runtime.interactive_history_index(observation_scope='alpha')
    with pytest.raises(ValueError):
        runtime.clear_history_index(before=before)
    with runtime.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM runtime_history_index').fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM runtime_history_index_maintenance').fetchone()[0] == 0


def test_old_index_maintenance_audit_survives_time_filter_migration(tmp_path):
    runtime, task, _ = make_history(tmp_path)
    digest = runtime.task(task)['project_digest']
    with runtime.store.session() as db:
        db.execute('DROP TABLE runtime_history_index_maintenance')
        db.execute("""CREATE TABLE runtime_history_index_maintenance (
            id INTEGER PRIMARY KEY, observation_scope TEXT, project_digest TEXT,
            cleared_count INTEGER NOT NULL, reason TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("INSERT INTO runtime_history_index_maintenance (observation_scope,project_digest,cleared_count,reason) VALUES (?,?,?,?)",
                   ('alpha', digest, 2, 'old'))
    reopened = RuntimeStore(Store(runtime.store.path))
    audit, = reopened.history_index_maintenance(observation_scope='alpha', project_digest=digest)
    assert audit['cleared_count'] == 2 and audit['reason'] == 'old'
    assert audit['before_time'] is None
    assert reopened.task(task)['goal'] == '研究架构'


def test_index_time_filter_keeps_other_project_and_newer_index(tmp_path):
    runtime, task, _ = make_history(tmp_path)
    other, _ = runtime.create_submission('其他项目', '保留', system_messages=lambda _: (),
                                         observation_scope='beta', project_key='乙')
    runtime.interactive_history_index(observation_scope='alpha')
    runtime.interactive_history_index(observation_scope='beta')
    with runtime.store.session() as db:
        db.execute("UPDATE runtime_history_index SET indexed_at='2026-11-01 00:00:00'")
    result = runtime.clear_history_index(observation_scope='alpha',
        project_digest=runtime.task(task)['project_digest'], before='2026-11-02T00:00:00Z')
    assert result['cleared_count'] == 1
    assert [row['task_id'] for row in cached_rows(runtime)] == [other]
    assert runtime.clear_history_index(before='2026-10-31T00:00:00Z')['cleared_count'] == 0

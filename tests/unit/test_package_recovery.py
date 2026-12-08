import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest

from personal_ai.persistence.database import StateConflict
from personal_ai.runtime.contracts import ToolCall
from personal_ai.skills.package_recovery import recover_package_revision
from test_package_candidates import setup, replay_sources


@pytest.fixture
def recovery(setup, replay_sources):
    library, runtime, candidates, _, args = setup
    path, sources = replay_sources
    task = args['task_id']
    with library.store.session() as db:
        session = db.execute('SELECT session_id FROM runtime_artifacts WHERE id=?', (args['artifact_id'],)).fetchone()[0]
    call = runtime.record_tool_call(task, session, ToolCall('original-read', 'read', {'path': str(path)}))
    runtime.finish_tool_call(call, status='ok', content=json.dumps({'status': 'ok', 'summary': path.read_text()}))
    with library.store.session() as db:
        message = db.execute('SELECT max(id) FROM runtime_messages WHERE session_id=?', (session,)).fetchone()[0]
        # Fixture models a read completed before the frozen artifact; no production state is edited.
        db.execute("UPDATE runtime_artifacts SET created_at='9999-12-31' WHERE id=?", (args['artifact_id'],))
    sources['project/main.py']['message_id'] = message
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 4)
    job = candidates.claim_execution()
    candidates.finish_execution(job, 'waiting', 'old_failure')
    with library.store.session() as db:
        db.execute("INSERT INTO skill_package_candidate_calls VALUES (?,'candidate',1,'old','null')", (number,))
        db.execute("INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket) VALUES ('skill_package_revision',?,1,'','fixture','candidate',?,'validation')", (number, number))
    return number, sources, path, call, job


def test_history_recovery_preserves_original_budget_and_never_reads_current_file(setup, recovery):
    library, runtime, candidates, _, args = setup
    number, sources, path, call, job = recovery
    old = candidates.baseline(number)['inputs']
    original_text = path.read_text()
    path.write_text('当前文件已经改变，不能用于恢复。')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: recover_package_revision(candidates, number, sources), range(2)))
    assert results[0] == results[1]
    new = results[0]['recovered']
    status = candidates.status(new)
    assert status['execution'] is None
    assert status['historical_recovery'][0]['original'] == number
    assert status['dispatch_budget'] == {'base_limit': 4, 'additional_calls': 0, 'total_limit': 4, 'used': 1}
    assert status['candidate_rounds_used'] == 1
    assert status['validation_plan'] is None
    assert candidates.baseline(new)['inputs']['plan_execution_limit'] == 1
    assert candidates.replay_materials(new) == {'project/main.py': original_text}
    assert candidates.replay_cases(new) == []
    with library.store.session() as db:
        assert json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()[0]) == old
        evidence = json.loads(db.execute('SELECT evidence FROM skill_package_recoveries').fetchone()[0])
        assert evidence['original_execution']['error'] == 'old_failure'
        assert evidence['reads'][0]['tool_record_id'] == call
        with pytest.raises(StateConflict, match='授权已变化'):
            candidates.require_execution(db, job)
    with pytest.raises(StateConflict, match='模型与总额度'):
        candidates.authorize_execution(new, None, 8)
    with pytest.raises(StateConflict, match='已建立历史恢复'):
        recover_package_revision(candidates, new, sources)
    with pytest.raises(StateConflict, match='不能更换历史证据'):
        recover_package_revision(candidates, number, {'new.md': sources['project/main.py']})


@pytest.mark.parametrize('bad', ['hash', 'path', 'role', 'call_id', 'status', 'offset', 'truncated', 'unknown', 'rounds', 'late', 'session'])
def test_recovery_rejects_invalid_evidence_atomically(setup, recovery, bad):
    library, runtime, candidates, _, _ = setup
    number, sources, path, call, job = recovery
    if bad == 'session':
        _, other_session = runtime.create_submission('另一个任务', '另一个任务', system_messages=lambda _: (), mode='interactive')
    source = sources['project/main.py']
    with library.store.session() as db:
        if bad == 'hash': source['sha256'] = '0' * 64
        elif bad == 'path': source['path'] = str(path.with_name('different.py'))
        elif bad == 'role': db.execute("UPDATE runtime_messages SET role='assistant' WHERE id=?", (source['message_id'],))
        elif bad == 'call_id': db.execute("UPDATE runtime_messages SET tool_call_id='fake' WHERE id=?", (source['message_id'],))
        elif bad == 'status': db.execute("UPDATE runtime_tool_calls SET status='unknown' WHERE id=?", (call,))
        elif bad == 'offset': db.execute("UPDATE runtime_tool_calls SET argument_keys='[\"offset\",\"path\"]' WHERE id=?", (call,))
        elif bad == 'truncated':
            text = '[Showing lines 1-2 of 9. Use offset=3 to continue.]'
            source['sha256'] = sha256(text.encode()).hexdigest()
            db.execute('UPDATE runtime_messages SET content=? WHERE id=?', (json.dumps({'status': 'ok', 'summary': text}), source['message_id']))
        elif bad == 'unknown': db.execute('UPDATE skill_package_candidate_calls SET response=NULL WHERE candidate=?', (number,))
        elif bad == 'rounds':
            for attempt in (2, 3): db.execute("INSERT INTO skill_package_candidate_calls VALUES (?,'candidate',?,'old','null')", (number, attempt))
        elif bad == 'late': db.execute("UPDATE runtime_artifacts SET created_at='1900' WHERE id=1")
        elif bad == 'session': db.execute('UPDATE runtime_messages SET session_id=? WHERE id=?', (other_session, source['message_id']))
    with pytest.raises(StateConflict): recover_package_revision(candidates, number, sources)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_recoveries').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 1
        assert db.execute('SELECT superseded_by FROM skill_package_revision_lineage WHERE candidate=?', (number,)).fetchone()[0] is None


def test_formal_recovery_api_auth_validation_and_no_dispatch(setup, recovery, tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    _, _, candidates, _, _ = setup
    number, sources, _, _, _ = recovery
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    route = f'/skill-library/revisions/{number}/historical-recovery'
    body = {'allow_historical_recovery': True, 'sources': sources}
    headers = {'Authorization': 'Bearer test-token'}
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=headers, json=body | {'extra': True}).status_code == 422
        assert client.post(route, headers=headers, json={'sources': sources}).status_code == 422
        response = client.post(route, headers=headers, json=body).raise_for_status().json()
        assert client.post(route, headers=headers, json=body).json() == response
        new = response['recovered']
        status = client.get(f'/skill-library/revisions/{new}', headers=headers).raise_for_status().json()
        assert status['execution'] is None
        assert status['usage']['attempted_dispatches'] == 0
        assert not status['published']
        publish = client.post(f'/skill-library/revisions/{new}/publish', headers=headers,
                              json={'evaluation_id': 1, 'expected_policy_revision': 1})
        assert publish.status_code == 409
        assert '历史证据恢复' in publish.text

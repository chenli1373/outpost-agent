import sqlite3

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.skills.registry import SkillVersions

AUTH = {'Authorization': 'Bearer test-token'}


def test_model_only_authorization_works_without_personal_skill_or_intake(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'material.md').write_text('不能自动发送的材料')
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return 'unexpected'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        store = Store(tmp_path / 'tickets.sqlite3')
        assert SkillVersions(store).current(str(inbox)) is None
        body = {'enabled': True, 'model_only': True, 'daily_model_limit': 3}
        assert client.put('/inbox/policy', json=body).status_code == 409
        body['declared_public_or_synthetic'] = True
        assert client.put('/inbox/policy', json=body | {'daily_model_limit': None}).status_code == 409
        result = client.put('/inbox/policy', json=body).raise_for_status().json()
        assert result['authorized'] and result['model_only'] and not result['enabled']
        epoch = store.authorization_epoch(inbox, 'test')
        # Turning intake on still requires a personal Skill and cannot alter the valid grant on failure.
        assert client.put('/inbox/policy', json=body | {'model_only': False}).status_code == 409
        assert store.authorization_epoch(inbox, 'test') == epoch
        assert not store.intake_enabled(inbox)
        policy = client.put('/skills/observation-policy', params={'project_key': '甲'},
                            json={'extract_enabled': True}).raise_for_status().json()
        assert policy['extract_enabled'] and not policy['publish_enabled']
        assert store.list() == [] and calls == []
        revoked = client.put('/inbox/policy', json={'enabled': False}).raise_for_status().json()
        assert not revoked['authorized'] and not revoked['enabled']
        assert client.put('/skills/observation-policy', params={'project_key': '乙'},
                          json={'extract_enabled': True}).status_code == 409
        assert calls == []


def test_model_only_returns_automatic_queue_and_preserves_manual_queue(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    inbox = tmp_path / 'inbox'
    store.configure_inbox(inbox, 'research')
    store.set_auto(inbox, True, daily_limit=5)
    automatic = store.ingest(str(inbox / 'automatic.md'), 'a', 'auto', 'skill', inbox=inbox, auto_model='test')
    manual = store.ingest(str(inbox / 'manual.md'), 'm', 'manual', 'skill', inbox=inbox)
    # The fixture models an already explicitly queued ticket; it does not execute a model.
    with store.session() as db:
        db.execute("UPDATE tickets SET status='queued',auto_queued=0 WHERE id=?", (manual,))
    epoch = store.authorization_epoch(inbox, 'test')
    store.set_auto(inbox, True, automatic_intake=False)
    assert store.authorization_epoch(inbox, 'test') > epoch
    assert store.get(automatic)['status'] == 'observed'
    assert store.get(manual)['status'] == 'queued'
    new = store.ingest(str(inbox / 'new.md'), 'n', 'new', 'skill', inbox=inbox, auto_model='test')
    assert store.get(new)['status'] == 'observed'
    reopened = Store(store.path)
    assert reopened.auto_enabled(inbox) and not reopened.intake_enabled(inbox)
    assert reopened.claim_from([inbox], 'test')['id'] == manual


def test_model_only_scheduler_rejects_late_automatic_queue(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    inbox = tmp_path / 'inbox'
    store.configure_inbox(inbox, 'research')
    store.set_auto(inbox, True, daily_limit=3, automatic_intake=False)
    number = store.ingest(str(inbox / 'late.md'), 'late', 'late', 'skill', inbox=inbox)
    with store.session() as db:
        db.execute("UPDATE tickets SET status='queued',auto_queued=1 WHERE id=?", (number,))
    assert not store.has_runnable_ticket([inbox], 'test')
    assert store.claim_from([inbox], 'test') is None
    store.set_auto(inbox, True)
    assert store.claim_from([inbox], 'test')['id'] == number


def test_legacy_source_policy_migrates_without_resetting_authorization(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    inbox = tmp_path / 'inbox'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE inbox_policies(source TEXT PRIMARY KEY,workflow TEXT NOT NULL,
                    model TEXT,paused INTEGER NOT NULL DEFAULT 0,epoch INTEGER NOT NULL DEFAULT 0)''')
        db.execute("INSERT INTO inbox_policies VALUES (?,'research','test',0,7)", (str(inbox),))
    store = Store(path)
    assert store.authorization_epoch(inbox, 'test') == 7
    assert store.intake_enabled(inbox)
    store.set_auto(inbox, True, automatic_intake=False)
    epoch = store.authorization_epoch(inbox, 'test')
    reopened = Store(path)
    assert reopened.authorization_epoch(inbox, 'test') == epoch
    assert not reopened.intake_enabled(inbox)


def test_model_only_can_reach_background_extraction_without_personal_skill(tmp_path):
    from time import monotonic, sleep
    from personal_ai.runtime import RuntimeService, RuntimeStore

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        assert '你是经验 Agent。只有多份独立观察' in prompt
        return '{"no_change":"insufficient_skill_evidence"}'

    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, runtime_service=service, interval=0.01), headers=AUTH) as client:
        assert SkillVersions(store).current(str(inbox)) is None
        client.put('/inbox/policy', json={'enabled': True, 'model_only': True,
            'declared_public_or_synthetic': True, 'daily_model_limit': 3}).raise_for_status()
        params = {'project_key': '合成项目'}
        client.put('/skills/observation-policy', params=params, json={'extract_enabled': True}).raise_for_status()
        # Synthetic persisted executions isolate the authorization/scheduler integration;
        # they are not real-model or product acceptance evidence.
        for index in range(3):
            task, session = runtime.create_submission(f'合成输入{index}', f'合成输入{index}',
                skill_scope='research', project_key='合成项目', observation_scope=str(inbox), system_messages=lambda _: ())
            artifact = runtime.complete_reply(task, session, f'合成回复{index}', turn_detail={})['id']
            if index < 2:
                runtime.accept_artifact(task, artifact)
            runtime.record_observation_review(task, artifact, inbox, 'pass', model='test', findings=[])
        batch, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
        request = {'observation_ids': batch['observation_ids'], 'change_kind': 'auto',
            'allow_public_evaluation': True, 'real_holdouts': True,
            'regression_observation_ids': batch['observation_ids'][:2],
            'cases': [{'name': '合成留出甲', 'packet': '独立合成材料甲'},
                      {'name': '合成留出乙', 'packet': '独立合成材料乙'}]}
        response = client.post(f'/skills/observation-batches/{batch["id"]}/trial', params=params, json=request)
        assert response.status_code == 200, response.text
        deadline = monotonic() + 5
        while monotonic() < deadline:
            updated, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
            if updated['trial']['status'] == 'no_change':
                break
            sleep(0.02)
        else:
            raise AssertionError(updated)
        assert len(calls) == 1
        assert store.automatic_usage()['used'] == 1
        assert store.auto_enabled(inbox) and not store.intake_enabled(inbox)
        assert SkillVersions(store).current(str(inbox)) is None
        assert store.list() == []

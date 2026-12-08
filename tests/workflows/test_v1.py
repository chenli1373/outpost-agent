import asyncio
import json
from hashlib import sha256
from time import monotonic, sleep

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.application.intake import scan
from personal_ai.persistence.database import Store

AUTH = {'Authorization': 'Bearer test-token'}
ENABLE = {'enabled': True, 'declared_public_or_synthetic': True, 'daily_model_limit': 30}


def wait_status(client, ticket_id, status):
    until = monotonic() + 3
    while monotonic() < until:
        ticket = client.get(f'/tickets/{ticket_id}', headers=AUTH).json()
        if ticket.get('status') == status:
            return ticket
        sleep(0.02)
    raise AssertionError(ticket)


def test_scan_snapshots_versions_and_skips_symlinks(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    packet = inbox / 'packet.md'
    packet.write_text('original')
    (inbox / 'link.md').symlink_to(packet)
    assert scan(inbox, store, skill_version='technical-research-v1') == [1]
    assert scan(inbox, store, skill_version='technical-research-v1') == []
    assert len(store.scan_notes()) == 1
    packet.write_text('changed')
    assert scan(inbox, store, skill_version='technical-research-v1') == [2]
    assert store.get(1)['input'] == 'original'
    assert store.get(2)['status'] == 'observed'


def test_restart_keeps_queue_but_requires_manual_retry(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    store.set_auto(tmp_path, True, daily_limit=30)
    store.ingest(str(tmp_path / 'a.md'), 'a', 'first', 'technical-research-v1', auto_model='test')
    store.ingest(str(tmp_path / 'b.md'), 'b', 'second', 'technical-research-v1', auto_model='test')
    assert store.claim(tmp_path)['id'] == 1
    store.change(1, 'running', 'running', draft='First attempt')
    assert store.claim(tmp_path) is None
    Store(store.path).recover()
    assert store.get(1)['status'] == 'interrupted'
    store.set_auto(tmp_path, False)
    assert store.claim(tmp_path) is None
    store.set_auto(tmp_path, True)
    assert store.claim(tmp_path) is None
    store.requeue(2, 'observed')
    assert store.claim(tmp_path)['id'] == 2
    assert store.get(1)['attempts'] == 1
    store.requeue(1, 'interrupted')
    archived = store.get(1)
    assert archived['draft'] is None
    assert archived['previous_attempts'][0]['draft'] == 'First attempt'


def test_new_ticket_continues_when_optional_memory_read_fails(tmp_path, monkeypatch, caplog):
    from sqlite3 import OperationalError
    from personal_ai.personalization.memory import Memory

    calls = []

    def unavailable(*_args):
        raise OperationalError('private storage detail')

    async def runner(prompt):
        calls.append(prompt)
        return ('合成初稿' if len(calls) == 1 else '{"verdict":"pass","findings":[]}')

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    monkeypatch.setattr(Memory, 'active_for', unavailable)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        (inbox / 'brief.md').write_text('合成来源材料')
        ticket = wait_status(client, 1, 'ready')
    assert ticket['draft'] == '合成初稿' and len(calls) == 2
    assert '工单记忆读取失败' in caplog.text and 'private storage detail' not in caplog.text


def test_api_observe_review_revise_and_feedback(tmp_path):
    calls = []
    answers = iter(['Initial brief', json.dumps({'verdict': 'revise', 'findings': ['Need source']}),
                    'Revised brief', json.dumps({'verdict': 'pass', 'findings': []})])

    async def runner(prompt):
        calls.append(prompt)
        return next(answers)

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    packet = inbox / 'brief.md'
    packet.write_text('Question: Does source A prove this?')
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05)) as client:
        assert client.get('/tickets').status_code == 401
        assert client.get('/tickets', headers={'Authorization': 'Bearer wrong'}).status_code == 401
        assert client.post('/inbox/scan', headers=AUTH).status_code == 200
        wait_status(client, 1, 'observed')
        assert not calls
        assert client.put('/inbox/policy', headers=AUTH, json=ENABLE).status_code == 200
        assert client.post('/tickets/1/queue', headers=AUTH).status_code == 200
        result = wait_status(client, 1, 'ready')
        assert result['draft'] == 'Initial brief'
        assert result['revision'] == 'Revised brief'
        assert result['review_history'] == [
            {'attempt': 1, 'stage': 'Review', 'verdict': 'revise', 'findings': ['Need source']},
            {'attempt': 1, 'stage': 'Re-review', 'verdict': 'pass', 'findings': []},
        ]
        assert json.loads(result['review']) == {'verdict': 'pass', 'findings': []}
        assert len(calls) == 4
        stages = result['context_by_attempt'][0]['stages']
        for stage, prompt in zip(('Execution', 'Review', 'Revision', 'Re-review'), calls):
            assert stages[stage]['prompt_sha256'] == sha256(prompt.encode()).hexdigest()
        assert json.loads(calls[1].splitlines()[-1])['draft'] == 'Initial brief'
        assert json.loads(calls[3].splitlines()[-1])['draft'] == 'Revised brief'
        assert 'Initial brief' not in calls[3] and 'Need source' not in calls[3]
        assert all('Question: Does source A prove this?' in calls[i] for i in (1, 3))
        assert all('依据位置和必要改法' in calls[i] for i in (1, 3))
        assert '逐条将审查意见与原始记录核对' in calls[2] and 'Need source' in calls[2]
        response = client.post('/tickets/1/feedback', headers=AUTH, json={
            'decision': 'accept', 'reason': 'Reviewed sources', 'edited': 'My edit',
        }).json()
        assert response['draft'] == 'Initial brief'
        assert response['edited'] == 'My edit'
        assert response['status'] == 'accepted'
        assert packet.read_text() == 'Question: Does source A prove this?'
        observations = client.get('/skills/observations', headers=AUTH)
        assert observations.status_code == 200
        assert observations.json()['observations'][0]['accepted'] == 1


def test_returned_ticket_can_be_queued_for_a_new_attempt(tmp_path):
    answers = iter(['English draft', json.dumps({'verdict': 'pass', 'findings': []}),
                    'Chinese draft', json.dumps({'verdict': 'pass', 'findings': []})])

    async def runner(_prompt):
        return next(answers)

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'weekly.md').write_text('Progress record')
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03)) as client:
        client.put('/inbox/policy', headers=AUTH, json=ENABLE).raise_for_status()
        wait_status(client, 1, 'observed')
        client.post('/tickets/1/queue', headers=AUTH).raise_for_status()
        wait_status(client, 1, 'ready')
        client.post('/tickets/1/feedback', headers=AUTH, json={
            'decision': 'return', 'reason': '主体必须使用中文',
        }).raise_for_status()
        client.post('/tickets/1/queue', headers=AUTH).raise_for_status()
        result = wait_status(client, 1, 'ready')
        assert result['draft'] == 'Chinese draft'
        assert result['attempts'] == 2
        assert result['previous_attempts'][0]['draft'] == 'English draft'
        assert [(entry['attempt'], entry['stage']) for entry in result['review_history']] == [
            (1, 'Review'), (2, 'Review'),
        ]


def test_unexpected_review_failure_preserves_draft_and_scheduler(tmp_path):
    calls = 0

    async def runner(_prompt):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError('unexpected adapter failure')
        if calls == 4:
            return json.dumps({'verdict': 'pass', 'findings': []})
        return '已保存的草稿'

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'a.md').write_text('第一份材料')
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05)) as client:
        client.post('/inbox/scan', headers=AUTH).raise_for_status()
        client.put('/inbox/policy', headers=AUTH, json=ENABLE).raise_for_status()
        client.post('/tickets/1/queue', headers=AUTH).raise_for_status()
        first = wait_status(client, 1, 'failed')
        assert first['draft'] == '已保存的草稿'
        assert first['attempts'] == 1
        assert first['error'] == '工单执行异常（RuntimeError）'
        (inbox / 'b.md').write_text('第二份材料')
        assert wait_status(client, 2, 'ready')['attempts'] == 1
        assert calls == 4


def test_cancel_leaves_api_responsive_and_stops_run(tmp_path):
    observed = []

    async def runner(_prompt):
        try:
            await asyncio.sleep(60)
        finally:
            observed.append('stopped')

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05)) as client:
        client.put('/inbox/policy', headers=AUTH, json=ENABLE).raise_for_status()
        (inbox / 'brief.md').write_text('Public material')
        wait_status(client, 1, 'running')
        assert client.post('/tickets/1/cancel', headers=AUTH).json()['status'] == 'cancelled'
        assert observed == ['stopped']

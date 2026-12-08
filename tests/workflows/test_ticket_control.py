import json

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from test_v1 import AUTH, ENABLE, wait_status


def test_attention_groups_authorization_and_keeps_normal_drafts_out(tmp_path):
    inbox = tmp_path / 'research'
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '独立审查 Agent' not in prompt:
            return 'Draft artifact'
        verdict = 'missing_evidence' if 'Evidence missing' in prompt else 'pass'
        return json.dumps({'verdict': verdict, 'findings': [] if verdict == 'pass' else ['缺少结论所需原始记录。']})

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        (inbox / 'a.md').write_text('Evidence missing')
        (inbox / 'b.md').write_text('Complete source')
        wait_status(client, 2, 'observed')
        alert, = client.get('/attention').raise_for_status().json()
        assert alert['type'] == 'authorization' and set(alert['ticket_ids']) == {1, 2}
        assert {'missing', 'action', 'otherwise'} <= alert.keys()
        assert client.get('/attention').json() == [alert] and not calls

        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        for ticket in (1, 2):
            client.post(f'/tickets/{ticket}/queue').raise_for_status()
        wait_status(client, 1, 'needs_input')
        wait_status(client, 2, 'ready')
        alert, = client.get('/attention').raise_for_status().json()
        assert alert['type'] == 'missing_input' and alert['ticket_id'] == 1


def test_replacement_is_explicit_atomic_and_preserves_old_artifact(tmp_path):
    inbox, weekly = tmp_path / 'research', tmp_path / 'weekly'
    inbox.mkdir()
    weekly.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '独立审查 Agent' in prompt:
            verdict = 'missing_evidence' if 'Original incomplete record' in prompt else 'pass'
            return json.dumps({'verdict': verdict, 'findings': [] if verdict == 'pass' else ['缺少结论所需原始记录。']})
        return 'First draft' if 'Original incomplete record' in prompt else 'Replacement draft'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        path = inbox / 'packet.md'
        path.write_text('Original incomplete record')
        old = wait_status(client, 1, 'needs_input')
        client.post('/inbox/pause').raise_for_status()
        path.write_text('Corrected source record')
        wait_status(client, 2, 'observed')
        assert client.get('/tickets/1').json()['superseded_by'] is None
        assert len(calls) == 2

        (weekly / 'other.md').write_text('Review from a different inbox')
        wait_status(client, 3, 'observed')
        assert client.post('/tickets/1/replace', json={'replacement_id': 3}).status_code == 409
        client.put('/inbox/policy', json={'enabled': False}).raise_for_status()
        assert client.post('/tickets/1/replace', json={'replacement_id': 2}).status_code == 409
        assert client.get('/tickets/1').json()['status'] == 'needs_input'
        client.put('/inbox/policy', json=ENABLE).raise_for_status()

        new = client.post('/tickets/1/replace', json={'replacement_id': 2}).raise_for_status().json()
        assert new['replaces'] == 1
        assert wait_status(client, 2, 'ready')['draft'] == 'Replacement draft'
        preserved = client.get('/tickets/1').raise_for_status().json()
        assert preserved['status'] == 'superseded' and preserved['superseded_by'] == 2
        assert preserved['input'] == old['input'] and preserved['draft'] == old['draft']
        assert client.post('/tickets/1/queue').status_code == 409
        assert client.post('/tickets/1/replace', json={'replacement_id': 2}).status_code == 409
        assert client.get('/attention?source=research').json() == []
        assert client.post('/inbox/scan').json()['created'] == []

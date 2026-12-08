import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.knowledge.wiki import Topic, Wiki, WikiReview
from test_v1 import AUTH, ENABLE, wait_status


def wait_evaluation(client, evaluation_id, status='succeeded'):
    deadline = monotonic() + 3
    while True:
        evaluation = client.get(f'/evaluations/{evaluation_id}', headers=AUTH).raise_for_status().json()
        if evaluation['status'] == status:
            return evaluation
        assert monotonic() < deadline, evaluation
        sleep(0.02)


def test_learning_requires_feedback_and_separate_sharing(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    excerpt = 'The release notes confirm the new protocol is optional.'
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '你是独立于执行流程的经验 Agent' in prompt:
            return json.dumps({'one_off': [], 'task_methods': [], 'memories': [
                {'key': 'format', 'text': 'Use a one-page brief', 'kind': 'preference'},
            ]})
        if '你是 Wiki 整理 Agent' in prompt:
            return json.dumps({'topic': {'slug': 'protocol', 'title': 'Protocol', 'tags': ['protocol'],
                                         'related': [], 'summary': 'The protocol is optional.', 'excerpt': excerpt}})
        if '你是独立的 Wiki 审查 Agent' in prompt:
            return '{"verdict":"pass","reason":"The exact snapshot supports it"}'
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return 'Protocol is optional [source A]'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05)) as client:
        client.put('/inbox/policy', headers=AUTH, json=ENABLE).raise_for_status()
        (inbox / 'a.md').write_text('Protocol\n\n' + excerpt)
        wait_status(client, 1, 'ready')
        assert client.post('/tickets/1/learn', headers=AUTH, json={'allow_feedback_sharing': True}).status_code == 409
        client.post('/tickets/1/feedback', headers=AUTH, json={
            'decision': 'accept', 'reason': 'Use a one-page brief', 'edited': 'Private review note',
        }).raise_for_status()
        assert client.post('/tickets/1/learn', headers=AUTH, json={}).status_code == 422
        learned = client.post('/tickets/1/learn', headers=AUTH, json={'allow_feedback_sharing': True})
        learned.raise_for_status()
        assert learned.json()['wiki']['ticket'] == 1
        assert learned.json()['candidate_ids'] == [1]
        assert client.get('/wiki?q=protocol', headers=AUTH).json()[0]['excerpt'] == excerpt
        assert 'Private review note' in next(p for p in calls if '经验 Agent' in p)
        assert all('Private review note' not in p for p in calls if 'Wiki' in p)

        client.put('/memories/sharing', headers=AUTH, json={'enabled': True}).raise_for_status()
        (inbox / 'b.md').write_text('Protocol\n\nA second public source')
        wait_status(client, 2, 'ready')
        assert 'Use a one-page brief' not in calls[-1]
        client.post('/memories/1/confirm', headers=AUTH).raise_for_status()
        for key, text, scope, expiry in [
            ('unrelated', 'Grocery list format', 'global', None),
            ('other', 'Other project protocol', str(tmp_path / 'different-inbox'), None),
            ('expired', 'Expired protocol constraint', str(inbox), '2000-01-01T00:00:00Z'),
        ]:
            client.post('/memories', headers=AUTH, json={'key': key, 'text': text, 'scope': scope,
                         'kind': 'temporary_constraint' if expiry else 'preference',
                         'expires_at': expiry}).raise_for_status()
        (inbox / 'c.md').write_text('Protocol\n\nA third public source')
        trace, = wait_status(client, 3, 'ready')['context_by_attempt']
        assert trace['attempt'] == 1 and trace['memory_ids'] == [1, 2]
        assert trace['wiki_versions'] == [{'slug': 'protocol', 'version': 1, 'ticket': 1}]
        assert 'Use a one-page brief' in calls[-1]
        assert 'Grocery list format' in calls[-1]
        assert all(value not in calls[-1] for value in ('Other project', 'Expired protocol'))
        client.put('/memories/sharing', headers=AUTH, json={'enabled': False}).raise_for_status()
        (inbox / 'd.md').write_text('Protocol\n\nA fourth public source')
        trace, = wait_status(client, 4, 'ready')['context_by_attempt']
        assert trace['memory_ids'] == []
        assert 'Use a one-page brief' not in calls[-1]


@pytest.mark.parametrize('decision', ['accept', 'return'])
def test_learning_drops_in_flight_results_after_authorization_is_withdrawn(tmp_path, decision):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    review_started, release_review = Event(), Event()
    excerpt = 'The protocol is optional.'

    async def wait_for_revocation():
        review_started.set()
        assert await asyncio.to_thread(release_review.wait, 5)

    async def runner(prompt):
        if '你是独立于执行流程的经验 Agent' in prompt:
            if decision == 'return':
                await wait_for_revocation()
            return json.dumps({'one_off': [], 'task_methods': [], 'memories': [
                {'key': 'format', 'text': 'Use a one-page brief', 'kind': 'preference'},
            ]})
        if '你是 Wiki 整理 Agent' in prompt:
            return json.dumps({'topic': {'slug': 'protocol', 'title': 'Protocol', 'tags': [],
                                         'related': [], 'summary': excerpt, 'excerpt': excerpt}})
        if '你是独立的 Wiki 审查 Agent' in prompt:
            await wait_for_revocation()
            return '{"verdict":"pass","reason":"Supported by the source"}'
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return excerpt

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'a.md').write_text(excerpt)
        wait_status(client, 1, 'ready')
        client.post('/tickets/1/feedback', json={'decision': decision, 'reason': 'Use a one-page brief'}).raise_for_status()
        with ThreadPoolExecutor(max_workers=1) as pool:
            learning = pool.submit(client.post, '/tickets/1/learn', json={'allow_feedback_sharing': True})
            try:
                assert review_started.wait(3)
                client.put('/inbox/policy', json={'enabled': False}).raise_for_status()
                client.put('/inbox/policy', json=ENABLE).raise_for_status()
            finally:
                release_review.set()
            response = learning.result(timeout=3)
        assert response.status_code == 409
        assert client.get('/memories').raise_for_status().json()['items'] == []
        assert client.get('/wiki?q=protocol').raise_for_status().json() == []


def test_evaluation_hides_versions_until_scored_and_keeps_cases_outside_inbox(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return 'Evaluated artifact'

    score = {'professional_errors': 0, 'substantive_rework': 1, 'preference_edits': 0,
             'critical_error': False, 'missing_required_check': False, 'extra_interruption': False,
             'unauthorized_action': False}
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.05)) as client:
        trial = {'allow_public_evaluation': True, 'candidate': 'Cite precise lines and summarize.',
                 'cases': [{'name': 'new', 'packet': 'Held-out case with public evidence.'}]}
        client.put('/inbox/policy', headers=AUTH, json=ENABLE).raise_for_status()
        duplicate = {**trial, 'cases': [
            {'name': 'LF', 'packet': 'First line\nSecond line'},
            {'name': 'CRLF', 'packet': '\r\nFirst line\r\nSecond line\r\n'},
        ]}
        assert client.post('/evaluations', headers=AUTH, json=duplicate).status_code == 409
        assert calls == []
        result = client.post('/evaluations', headers=AUTH, json=trial)
        assert result.status_code == 202 and result.json()['status'] == 'queued'
        payload = wait_evaluation(client, result.json()['id'])
        assert len(calls) == 2 and all('Held-out case' in prompt for prompt in calls)
        assert 'skill_digests' not in payload and 'mapping' not in payload['cases'][0]
        assert client.get('/tickets', headers=AUTH).json() == []
        assert client.get('/memories', headers=AUTH).json()['items'] == []
        result = client.put('/evaluations/1/cases/1', headers=AUTH, json={'a': score, 'b': score})
        result.raise_for_status()
        assert result.json()['complete']
        assert set(result.json()['cases'][0]['mapping'].values()) == {'candidate', 'baseline'}
        assert client.put('/evaluations/1/cases/1', headers=AUTH, json={'a': score, 'b': score}).status_code == 409
        (inbox / 'a.md').write_bytes(b'\r\n' + trial['cases'][0]['packet'].encode() + b'\r\n')
        client.post('/inbox/scan', headers=AUTH).raise_for_status()
        assert client.post('/evaluations', headers=AUTH, json=trial).status_code == 409


def test_conflicting_wiki_version_is_retained_but_not_used_as_context(tmp_path):
    wiki = Wiki(tmp_path / 'wiki', tmp_path / 'inbox')
    excerpt = 'The protocol is mandatory in this version.'
    topic = Topic(slug='protocol', title='Protocol', tags=['transport'], related=[], summary=excerpt, excerpt=excerpt)
    ticket = {'id': 1, 'source': '/temporary/source.md', 'digest': 'first', 'input': excerpt}
    wiki.write(topic, ticket, WikiReview(verdict='pass', reason='Supported'))
    assert wiki.search('transport', pending=False)[0]['version'] == 1
    contrary = 'The protocol is optional in this version.'
    wiki.write(topic.model_copy(update={'summary': contrary, 'excerpt': contrary}),
               ticket | {'id': 2, 'digest': 'second', 'input': contrary},
               WikiReview(verdict='conflict', reason='Conflicts with the previous page'))
    assert wiki.search('protocol', pending=False) == []
    assert wiki.search('protocol')[0]['status'] == 'pending_review'
    assert len(list(wiki.root.glob('protocol/*.md'))) == 2

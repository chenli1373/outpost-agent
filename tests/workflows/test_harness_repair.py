import asyncio
import json
import sqlite3
from contextlib import closing
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from personal_ai.adapters.pi.runner import WorkerError
from personal_ai.agents.reviewer import ReviewFormat
from personal_ai.application.harness_repair import approve_review_format
from personal_ai.persistence.database import Store
from personal_ai.workflows import Workflow
from personal_ai.interfaces.http.api import create_app
from test_v1 import AUTH, ENABLE, wait_status


FIXTURE = {'packet': '合成材料：验收结果为失败。', 'draft': '验收通过。',
           'expected_verdict': 'revise', 'allow_public_evaluation': True}


def test_review_format_approval_serializes_evidence_check_and_publication(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state.sqlite3')
    scope = tmp_path / 'inbox'
    repair_id = store.start_repair('harness_review_format', scope)
    store.record_repair_attempt(repair_id, {'candidate': {'hint': '只输出 JSON。'}})
    store.finish_repair(repair_id, 'needs_review')
    verification_id = store.start_repair('harness_review_format_verification', scope)
    store.record_repair_attempt(verification_id, {
        'source_repair_id': repair_id, 'model': 'test', 'contract': 'contract', 'baseline_repair_id': None,
        'baseline': {'status': 'invalid_review_response'}, 'candidate': {'status': 'passed'},
    })
    store.finish_repair(verification_id, 'completed')
    list_verifications = store.review_format_verifications

    def check_with_concurrent_writer(*args, **kwargs):
        evidence = list_verifications(*args, **kwargs)
        with closing(sqlite3.connect(store.path, timeout=0)) as competing:
            with pytest.raises(sqlite3.OperationalError, match='database is locked'):
                competing.execute('BEGIN IMMEDIATE')
        return evidence

    monkeypatch.setattr(store, 'review_format_verifications', check_with_concurrent_writer)
    release = approve_review_format(store, scope, 'test', 'contract', repair_id)
    assert (release['repair_id'], release['evidence']) == (repair_id, [verification_id])


def test_harness_repair_replays_wrong_verdict_and_keeps_candidate_for_review(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []
    replies = iter(['```json\n{}\n```', '{"hint":"只返回完整的 JSON 对象。"}',
                    '{"verdict":"pass","findings":[]}', '{"hint":"删除 JSON 之外的包裹文本。"}',
                    '{"verdict":"revise","findings":["验收结果为失败"]}'])

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        route = '/repairs/review-format'
        assert client.post(route, json=FIXTURE).status_code == 409
        assert client.post(route, json=FIXTURE | {'allow_public_evaluation': False}).status_code == 422
        assert calls == []
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.post(route, json=FIXTURE).raise_for_status().json()
        assert repair['status'] == 'needs_review'
        assert repair['history'][0]['error'] == 'unexpected_review_verdict'
        assert repair['history'][0]['change'] == 'format_hint'
        assert repair['history'][0]['verdict'] == 'pass'
        assert repair['history'][0]['expected_verdict'] == 'revise'
        assert 'candidate' not in repair['history'][0]
        assert repair['history'][1]['candidate'] == {'hint': '删除 JSON 之外的包裹文本。'}
        assert repair['history'][1]['verdict'] == 'revise'
        assert 'unexpected_review_verdict' in calls[3]
        assert '"change": "format_hint"' in calls[3]
        assert '"verdict": "pass"' in calls[3]
        assert '"expected_verdict"' not in calls[3]
        assert '只返回完整的 JSON 对象。' not in calls[3]
        for index in (0, 2, 4):
            assert FIXTURE['packet'] in calls[index] and FIXTURE['draft'] in calls[index]
        assert all(FIXTURE['packet'] not in calls[index] for index in (1, 3))
        assert client.get(f"/repairs/{repair['id']}").json() == repair
        alert, = client.get('/attention').raise_for_status().json()
        assert alert['type'] == 'harness_repair_review'
        assert alert['readiness'] == 'awaiting_verification'
        assert alert['verification_ids'] == []
        assert f'verify-review-format {repair["id"]}' in alert['action']


def test_harness_repair_stops_when_schema_failure_cannot_be_reproduced(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return '{"verdict":"revise","findings":["结果错误"]}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        assert repair['error'] == 'review_format_failure_not_reproduced'
        assert repair['attempts'] == 0 and len(calls) == 1
        baseline, = repair['history']
        assert baseline['verdict'] == 'revise' and baseline['verdict_matches_expected'] is True


def test_harness_repair_rejects_fence_operation_when_inner_schema_is_invalid(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []
    original = '```json\n{"verdict":"revise"}\n```'
    replies = iter([original, '{"operation":"unwrap_json_fence"}', '{"hint":"必须包含 findings。"}',
                    '{"verdict":"revise","findings":["原记录为失败，草稿误写通过。"]}'])

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        assert repair['status'] == 'needs_review'
        assert repair['history'][0]['error'] == 'invalid_format_proposal'
        assert repair['history'][0]['proposal_issues'] == ['operation_unavailable']
        assert repair['history'][1]['candidate'] == {'hint': '必须包含 findings。'}
        assert all('unwrap_json_fence' not in prompt for prompt in calls[1:3])
        assert [call['attempt'] for call in repair['usage']['calls']] == [0, 1, 2, 2]
        assert original not in str(repair)


def test_harness_repair_stops_after_three_invalid_proposals(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return '无效 JSON'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        assert repair['status'] == 'needs_review' and repair['error'] == 'review_format_repair_exhausted'
        assert len(calls) == 4
        assert [row['error'] for row in repair['history']] == ['invalid_format_proposal'] * 3
        assert all(row['proposal_issues'] == ['json_invalid'] for row in repair['history'])
        assert '"proposal_issues": ["json_invalid"]' in calls[-1]
        assert all('candidate' not in row for row in repair['history'])
        assert '无效 JSON' not in calls[-1]


def test_harness_repair_preserves_failed_replay_without_redispatch(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 3:
            raise WorkerError('sensitive provider failure detail', reason='provider_http_503')
        return '无效 JSON' if len(calls) == 1 else '{"hint":"只输出 JSON。"}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        assert repair['status'] == 'failed' and repair['error'] == 'provider_http_503'
        assert len(calls) == 3
        assert repair['history'][0]['error'] == 'provider_http_503'
        assert 'candidate' not in repair['history'][0]
        assert 'sensitive' not in str(repair)


@pytest.mark.parametrize(('baseline', 'candidate_verdict', 'comparison'), [
    ('无效 JSON', 'pass', 'improved'),
    ('{"verdict":"pass","findings":[]}', 'pass', 'tie'),
    ('{"verdict":"pass","findings":[]}', 'revise', 'regression'),
    ('无效 JSON', 'revise', 'both_failed'),
])
def test_harness_verification_compares_saved_hint_on_new_fixture(tmp_path, baseline, candidate_verdict, comparison):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    weekly = tmp_path / 'weekly'
    weekly.mkdir()
    source_fixture = FIXTURE | {'packet': FIXTURE['packet'] + '\n第二行是补充记录。'}
    replies = iter(['无效 JSON', '{"hint":"只输出 JSON，不加解释。"}',
                    '{"verdict":"revise","findings":["结果错误"]}', baseline,
                    json.dumps({'verdict': candidate_verdict,
                                'findings': [] if candidate_verdict == 'pass' else ['仍需修订。']})])
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, weekly_inbox=weekly), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        source = client.post('/repairs/review-format', json=source_fixture).raise_for_status().json()
        approval = {'repair_id': source['id']}
        assert client.put('/inbox/review-format', json=approval).status_code == 409
        route = f'/repairs/{source["id"]}/review-format-verification'
        new_fixture = FIXTURE | {'packet': '合成记录：已完成交接。', 'draft': '已交接。', 'expected_verdict': 'pass'}
        duplicate = source_fixture | {'packet': ' ' + source_fixture['packet'].replace('\n', '\r\n'),
                                      'expected_verdict': 'pass'}
        assert client.post(route, json=duplicate).status_code == 409
        client.put('/inbox/policy?source=weekly', json={'enabled': True, 'reviewed_and_authorized': True}).raise_for_status()
        assert client.post(route + '?source=weekly', json=new_fixture).status_code == 404
        assert len(calls) == 3
        result = client.post(route, json=new_fixture).raise_for_status().json()
        assert result['status'] == 'completed'
        evidence, = result['history']
        assert evidence['source_repair_id'] == source['id']
        assert evidence['comparison'] == comparison
        assert evidence['candidate']['verdict'] == candidate_verdict
        assert evidence['baseline']['status'] == ('passed' if baseline.startswith('{') else 'invalid_review_response')
        assert calls[4].replace('补充输出格式提示：只输出 JSON，不加解释。\n', '') == calls[3]
        assert new_fixture['packet'] in calls[3] and new_fixture['draft'] in calls[3]
        assert client.get(f'/repairs/{result["id"]}').json() == result
        replayed = client.post(route, json=new_fixture | {'draft': '\n' + new_fixture['draft'] + '\n'})
        assert replayed.raise_for_status().json() == result
        relabeled = new_fixture | {'draft': '\n' + new_fixture['draft'] + '\n',
                                   'expected_verdict': 'revise'}
        changed_verdict = client.post(route, json=relabeled)
        assert changed_verdict.status_code == 409
        assert '预期判定' in changed_verdict.json()['detail']
        assert len(client.get('/repairs').raise_for_status().json()) == 2
        assert client.get(f'/repairs/{source["id"]}').json() == source
        assert client.get('/inbox/review-format').json()['active_repair_id'] is None
        alert, = client.get('/attention?source=research').raise_for_status().json()
        assert client.get('/attention?source=weekly').raise_for_status().json() == []
        assert len(calls) == 5
        assert alert['verification_ids'] == [result['id']]
        assert alert['historical_verification_ids'] == []
        if comparison == 'tie':
            assert '另一份样例.json' in alert['action']
        expected_readiness = {'improved': 'awaiting_approval', 'tie': 'improvement_unproven',
                              'regression': 'verification_failed', 'both_failed': 'verification_failed'}
        assert alert['readiness'] == expected_readiness[comparison]
        assert ('approve-review-format' in alert['action']) == (comparison == 'improved')
        activation = client.put('/inbox/review-format', json=approval)
        if comparison == 'improved':
            assert activation.raise_for_status().json()['evidence'] == [result['id']]
            assert client.get('/inbox/review-format').json()['active_repair_id'] == source['id']
        else:
            assert activation.status_code == 409


def test_approved_hint_is_pinned_to_ticket_review_stages_and_can_be_rolled_back(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []
    passed = '{"verdict":"pass","findings":[]}'
    revise = '{"verdict":"revise","findings":["修正结果"]}'
    replies = iter(['无效 JSON', '{"hint":"只输出 JSON，不加解释。"}', revise, '无效 JSON', passed,
                    '草稿', revise, '修订稿', passed, '新草稿', passed])

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        source = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        route = f'/repairs/{source["id"]}/review-format-verification'
        client.post(route, json=FIXTURE | {'packet': '合成记录：已交接。', 'draft': '已交接。',
                                         'expected_verdict': 'pass'}).raise_for_status()
        client.put('/inbox/review-format', json={'repair_id': source['id']}).raise_for_status()
        assert client.get('/attention').json() == []
        (inbox / 'first.md').write_text('合成材料：第一次盘点')
        client.post('/inbox/scan').raise_for_status()
        first = wait_status(client, 1, 'ready')
        stages = first['context_by_attempt'][0]['stages']
        assert stages['Review']['review_format_repair_id'] == stages['Re-review']['review_format_repair_id'] == source['id']
        assert ['补充输出格式提示' in prompt for prompt in calls[5:9]] == [False, True, False, True]
        client.put('/inbox/review-format', json={'repair_id': None}).raise_for_status()
        assert client.get('/inbox/review-format').json()['active_repair_id'] is None
        (inbox / 'second.md').write_text('合成材料：第二次盘点')
        client.post('/inbox/scan').raise_for_status()
        second = wait_status(client, 2, 'ready')
        assert 'review_format_repair_id' not in second['context_by_attempt'][0]['stages']['Review']
        assert all('补充输出格式提示' not in prompt for prompt in calls[9:])


@pytest.mark.parametrize(('invalid_review', 'diagnosis'), [
    ('原始审查返回标记', 'json_invalid'),
    ('{"verdict":"pass","findings":["原始审查返回标记"]}', 'review_pass_has_findings'),
    ('{"verdict":"revise","findings":[]}', 'review_requires_findings'),
])
@pytest.mark.parametrize(('budget', 'repair_status', 'dispatches'), [(4, 'needs_review', 4), (2, 'failed', 2)])
def test_ticket_review_format_failure_triggers_bounded_repair(tmp_path, budget, repair_status, dispatches,
                                                             invalid_review, diagnosis):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []
    replies = iter(['工单草稿标记', invalid_review, '{"hint":"只输出 JSON。"}',
                    '{"verdict":"revise","findings":["数量不同"]}'])

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': budget}).raise_for_status()
        (inbox / 'ticket.md').write_text('原始工单材料标记')
        client.post('/inbox/scan').raise_for_status()
        ticket = wait_status(client, 1, 'failed')
        deadline = monotonic() + 3
        while monotonic() < deadline:
            repairs = client.get('/repairs').raise_for_status().json()
            if repairs and repairs[0]['status'] == repair_status:
                break
            sleep(0.02)
        repair, = repairs
        assert repair['status'] == repair_status
        detail = client.get(f'/repairs/{repair["id"]}').raise_for_status().json()
        assert detail['trigger']['ticket_id'] == ticket['id']
        assert detail['trigger']['stage'] == 'Review'
        assert detail['trigger']['diagnosis'] == diagnosis
        assert detail['trigger']['can_unwrap_json_fence'] is False
        assert len(calls) == dispatches
        if budget == 4:
            assert diagnosis in calls[2]
            assert 'pass 时为空数组' in calls[2]
            assert '合成核验记录' in calls[3]
            assert all(marker not in str(calls[2:]) for marker in ('原始工单材料标记', '工单草稿标记', '原始审查返回标记'))
            assert detail['history'][0]['candidate']['hint'] == '只输出 JSON。'
        else:
            assert detail['error'] == 'automatic_call_limit'
        assert client.get('/inbox/review-format').json()['active_repair_id'] is None
        assert client.get('/tickets/1').json()['status'] == 'failed'


@pytest.mark.parametrize('policy_change', ['revoke', 'pause_and_resume'])
def test_policy_change_during_automatic_repair_blocks_next_dispatch(tmp_path, policy_change):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    proposal_started = Event()
    release_proposal = Event()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return '工单草稿'
        if len(calls) == 2:
            return '无效 JSON'
        proposal_started.set()
        assert await asyncio.to_thread(release_proposal.wait, 3)
        return '{"hint":"只输出 JSON。"}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        try:
            assert proposal_started.wait(3)
            if policy_change == 'revoke':
                client.put('/inbox/policy', json={'enabled': False}).raise_for_status()
            else:
                client.post('/inbox/pause').raise_for_status()
                client.put('/inbox/policy', json=ENABLE).raise_for_status()
        finally:
            release_proposal.set()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            repair, = client.get('/repairs').raise_for_status().json()
            if repair['status'] == 'failed':
                break
            sleep(0.02)
        expected_error = {'revoke': 'review_format_authorization_changed',
                          'pause_and_resume': 'review_format_intake_paused'}[policy_change]
        assert repair['status'] == 'failed' and repair['error'] == expected_error
        assert len(calls) == 3


def test_pausing_inbox_ends_queued_automatic_repair(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    claim = Store.claim_review_format_repair
    allow_claim = Event()
    calls = []
    replies = iter(['工单草稿', '无效 JSON'])

    def claim_when_allowed(store):
        if allow_claim.is_set():
            return claim(store)
        return None

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    monkeypatch.setattr(Store, 'claim_review_format_repair', claim_when_allowed)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        wait_status(client, 1, 'failed')
        pending, = client.get('/repairs').raise_for_status().json()
        assert pending['status'] == 'queued'

        client.post('/inbox/pause').raise_for_status()
        allow_claim.set()
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.get(f'/repairs/{pending["id"]}').raise_for_status().json()
        assert repair['status'] == 'failed'
        assert repair['error'] == 'review_format_intake_paused'
        assert repair['usage']['attempted_dispatches'] == 0
        assert len(calls) == 2


def test_unexpected_automatic_repair_failure_leaves_scheduler_running(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    replies = iter(['原草稿', '无效 JSON', RuntimeError('unexpected repair error'),
                    '新草稿', '{"verdict":"pass","findings":[]}'])

    async def runner(prompt):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'first.md').write_text('第一份合成记录')
        client.post('/inbox/scan').raise_for_status()
        wait_status(client, 1, 'failed')
        deadline = monotonic() + 3
        while monotonic() < deadline:
            repair, = client.get('/repairs').raise_for_status().json()
            if repair['status'] == 'failed':
                break
            sleep(0.02)
        assert (repair['status'], repair['error']) == ('failed', 'RuntimeError')
        detail = client.get(f'/repairs/{repair["id"]}').raise_for_status().json()
        attempt, = detail['history']
        assert (attempt['attempt'], attempt['status'], attempt['error']) == (1, 'failed', 'RuntimeError')
        assert attempt['diagnosis'] == 'json_invalid'
        assert attempt['validation'] == 'review_schema_and_expected_verdict'
        (inbox / 'second.md').write_text('第二份合成记录')
        client.post('/inbox/scan').raise_for_status()
        assert wait_status(client, 2, 'ready')['draft'] == '新草稿'


@pytest.mark.parametrize('interrupted_stage', ['first_proposal', 'second_proposal', 'second_replay'])
def test_shutdown_records_in_progress_automatic_repair_attempt(tmp_path, interrupted_stage):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    call_started = Event()
    replies = ['原草稿', '无效 JSON']
    if interrupted_stage != 'first_proposal':
        replies.extend(['{"hint":"只返回 JSON。"}', '{"verdict":"pass","findings":["内部业务标记"]}'])
    if interrupted_stage == 'second_replay':
        replies.append('{"hint":"通过时问题列表必须为空。"}')
    completed = len(replies)
    responses, calls = iter(replies), []

    async def runner(prompt):
        calls.append(prompt)
        reply = next(responses, None)
        if reply is not None:
            return reply
        call_started.set()
        await asyncio.Future()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 6}).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        assert call_started.wait(3)
        repair, = client.get('/repairs').raise_for_status().json()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        result = client.get(f'/repairs/{repair["id"]}').raise_for_status().json()
        assert (result['status'], result['error']) == ('failed', 'cancelled')
        attempt = result['history'][-1]
        number = 1 if interrupted_stage == 'first_proposal' else 2
        assert (attempt['attempt'], attempt['status'], attempt['error']) == (number, 'failed', 'cancelled')
        assert attempt['diagnosis'] == 'json_invalid'
        assert result['attempts'] == number
        assert result['usage']['attempted_dispatches'] == completed - 1
        assert result['usage']['calls'][-1]['stop_reason'] == 'cancelled'
        assert len(calls) == completed + 1
        if number == 2:
            assert result['history'][0]['review_issues'] == ['review_pass_has_findings']
            assert 'review_pass_has_findings' in calls[4]
        assert '内部业务标记' not in str(result)
        assert client.get('/inbox/review-format').json()['active_repair_id'] is None
        # Re-reading after restart must not claim or dispatch a terminal repair.
        assert client.get(f'/repairs/{repair["id"]}').json() == result
        assert len(calls) == completed + 1


@pytest.mark.parametrize('drift', ['before_claim', 'during_proposal', 'published_baseline'])
def test_automatic_repair_stops_after_review_configuration_changes(tmp_path, monkeypatch, drift):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []
    claim_repair = Store.claim_review_format_repair

    def claim_with_drift(store):
        repair = claim_repair(store)
        if repair and drift == 'published_baseline':
            contract = repair['trigger']['contract']
            release_id = store.start_repair('harness_review_format', inbox)
            store.record_repair_attempt(release_id, {'candidate': {'hint': '返回一个完整的 JSON 对象。'}})
            store.finish_repair(release_id, 'needs_review')
            store.release_review_format(inbox, 'test', contract, release_id, [])
        elif repair:
            monkeypatch.setattr('personal_ai.application.harness_repair.review_contract', lambda checks, **kwargs: 'new contract')
        return repair

    if drift != 'during_proposal':
        monkeypatch.setattr(Store, 'claim_review_format_repair', claim_with_drift)

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 3:
            monkeypatch.setattr('personal_ai.application.harness_repair.review_contract', lambda checks, **kwargs: 'new contract')
        return ('已保存草稿', '无效 JSON', '{"hint":"请返回 JSON 对象。"}')[len(calls) - 1]

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        wait_status(client, 1, 'failed')
        deadline = monotonic() + 3
        while monotonic() < deadline:
            repairs = client.get('/repairs').raise_for_status().json()
            if any(item['status'] == 'failed' for item in repairs):
                break
            sleep(0.02)
        repair = next(item for item in repairs if item['status'] == 'failed')
        detail = client.get(f'/repairs/{repair["id"]}').raise_for_status().json()
        assert detail['error'] == 'review_format_baseline_changed'
        assert detail['trigger']['baseline_repair_id'] is None
        assert len(calls) == (3 if drift == 'during_proposal' else 2)
        ticket = client.get('/tickets/1').raise_for_status().json()
        assert ticket['status'] == 'failed' and ticket['draft'] == '已保存草稿'


def test_automatic_repair_runs_independent_observation_with_remaining_budget(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    review = '{"verdict":"revise","findings":["验收未通过"]}'
    replies = iter(['草稿', '无效 JSON', '{"hint":"只输出 JSON。"}', review, review, review])

    async def runner(prompt):
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 6}).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        wait_status(client, 1, 'failed')
        deadline = monotonic() + 3
        while monotonic() < deadline:
            repairs = client.get('/repairs').raise_for_status().json()
            if len(repairs) == 2 and repairs[0]['status'] == 'completed':
                break
            sleep(0.02)
        verification, candidate = repairs
        assert verification['status'] == 'completed'
        evidence, = client.get(f'/repairs/{verification["id"]}').raise_for_status().json()['history']
        assert evidence['source_repair_id'] == candidate['id'] and evidence['comparison'] == 'tie'
        assert client.put('/inbox/review-format', json={'repair_id': candidate['id']}).status_code == 409


@pytest.mark.parametrize('failure_stage', ['Review', 'Re-review'])
@pytest.mark.parametrize('changed_prompt', [False, True])
def test_manual_retry_resumes_timed_out_review(tmp_path, monkeypatch, failure_stage, changed_prompt):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompts = []
    prior = ['原始草稿'] if failure_stage == 'Review' else [
        '原始草稿', '{"verdict":"revise","findings":["修正事实"]}', '修订草稿']
    timeout_index = len(prior)

    async def runner(prompt):
        index = len(prompts)
        prompts.append(prompt)
        if index == timeout_index:
            raise WorkerError('Pi exceeded the per-call time limit', reason='timeout')
        return prior[index] if index < timeout_index else '{"verdict":"pass","findings":[]}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        failed = wait_status(client, 1, 'failed')
        assert [call['stage'] for call in failed['usage']['calls']][-1] == failure_stage
        assert len(prompts) == timeout_index + 1
        assert failed['draft'] == '原始草稿'
        if changed_prompt:
            from personal_ai.agents import reviewer

            original = reviewer.review_prompt
            monkeypatch.setattr(reviewer, 'review_prompt', lambda *args, **kwargs: original(*args, **kwargs) + '\n其他审查条件')
        client.post('/tickets/1/queue').raise_for_status()
        if not changed_prompt and failure_stage == 'Re-review':
            paused = wait_status(client, 1, 'budget_paused')
            assert paused['usage']['attempted_dispatches'] == 4
            assert 'dispatch_budget_exhausted' in paused['error']
            assert client.post('/tickets/1/queue').status_code == 409
            client.post('/tickets/1/queue?extra_calls=1').raise_for_status()
        ticket = wait_status(client, 1, 'failed' if changed_prompt else 'ready')
        assert ticket['attempts'] == 2
        assert ticket['previous_attempts'][0]['status'] == 'failed'
        assert ticket['draft'] == failed['draft'] and ticket['revision'] == failed['revision']
        if changed_prompt:
            assert ticket['error'] == '恢复审查时上下文已变化'
            assert len(prompts) == timeout_index + 1
        else:
            assert prompts[-1] == prompts[-2]
            last = ticket['usage']['calls'][-1]
            assert (last['attempt'], last['stage'], last['stop_reason']) == (2, failure_stage, 'completed')
        assert ticket['review_resume'] is None


def test_manual_retry_supersedes_in_flight_automatic_repair(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    proposal_started, release_proposal = Event(), Event()
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if len(prompts) == 3:
            proposal_started.set()
            assert await asyncio.to_thread(release_proposal.wait, 3)
        return ['原始草稿', '无效 JSON', '{"hint":"只返回 JSON 对象。"}', '重跑草稿',
                '{"verdict":"pass","findings":[]}'][len(prompts) - 1]

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        try:
            assert proposal_started.wait(3)
            assert client.post('/tickets/1/queue').raise_for_status().json()['status'] == 'queued'
        finally:
            release_proposal.set()
        ticket = wait_status(client, 1, 'ready')
        repair, = client.get('/repairs').raise_for_status().json()
        detail = client.get(f'/repairs/{repair["id"]}').raise_for_status().json()
        assert (repair['status'], repair['error']) == ('failed', 'review_format_origin_changed')
        assert detail['usage']['attempted_dispatches'] == 1
        assert ticket['attempts'] == 2 and ticket['draft'] == '重跑草稿'
        assert ticket['previous_attempts'][0]['draft'] == '原始草稿'


def test_repair_can_approve_fence_handling_using_identical_review_response(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    fenced = '```json\n{"verdict":"revise","findings":["修正结果"]}\n```'
    calls = []
    passed = '```json\n{"verdict":"pass","findings":[]}\n```'
    replies = iter([fenced, '{"operation":"unwrap_json_fence"}', fenced, fenced, '草稿', passed])

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        repair = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        assert repair['history'][0]['candidate'] == {'operation': 'unwrap_json_fence'}
        verified = client.post(f'/repairs/{repair["id"]}/review-format-verification', json=FIXTURE | {
            'packet': '合成交付记录显示验收失败。', 'draft': '验收通过。',
        }).raise_for_status().json()
        assert verified['history'][0]['comparison'] == 'improved'
        assert len(calls) == 4
        client.put('/inbox/review-format', json={'repair_id': repair['id']}).raise_for_status()
        assert client.get('/inbox/review-format').json()['active_repair_id'] == repair['id']
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        result = wait_status(client, 1, 'ready')
        assert result['context_by_attempt'][0]['stages']['Review']['review_format_repair_id'] == repair['id']


@pytest.mark.parametrize('invalid', [
    '附加说明\n```json\n{"verdict":"pass","findings":[]}\n```',
    '```json\n{"verdict":"pass","findings":[]}\n```\n附加说明',
    '```json\n{"verdict":"pass"}\n```',
    '```json\n{"verdict":"approve","findings":[]}\n```',
])
def test_fence_handling_rejects_extra_text_and_invalid_review_schema(invalid):
    with pytest.raises(ValidationError):
        ReviewFormat(operation='unwrap_json_fence').parse(invalid)


@pytest.mark.parametrize('model_only', [False, True])
@pytest.mark.parametrize(('stage', 'drift'), [
    ('Review', None), ('Re-review', None), ('Review', 'context'), ('Review', 'contract'),
    ('Review', 'pause_and_resume'),
])
def test_approval_resumes_only_failed_stage_of_origin_ticket(tmp_path, monkeypatch, stage, drift, model_only):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    revise = '{"verdict":"revise","findings":["修正结果"]}'
    passed = '{"verdict":"pass","findings":[]}'
    fence = lambda result: f'```json\n{result}\n```'
    prior = ['原始草稿', revise, '原始修订稿'] if stage == 'Re-review' else ['原始草稿']
    pause_during_recovery = drift == 'pause_and_resume'
    replies = iter([*prior, fence(passed), '{"operation":"unwrap_json_fence"}', fence(revise),
                    fence(revise), fence(revise if pause_during_recovery else passed)])
    calls = []
    review_started, release_review = Event(), Event()

    async def runner(prompt):
        calls.append(prompt)
        if pause_during_recovery and len(calls) == len(prior) + 5:
            review_started.set()
            assert await asyncio.to_thread(release_review.wait, 3)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'model_only': model_only}).raise_for_status()
        (inbox / 'ticket.md').write_text('合成记录')
        client.post('/inbox/scan').raise_for_status()
        if model_only:
            client.post('/tickets/1/queue').raise_for_status()
        wait_status(client, 1, 'failed')
        deadline = monotonic() + 3
        while monotonic() < deadline:
            repairs = client.get('/repairs').raise_for_status().json()
            if len(repairs) == 2 and repairs[0]['status'] == 'completed':
                break
            sleep(0.02)
        observed, candidate = repairs
        assert client.get(f'/repairs/{candidate["id"]}').json()['trigger']['can_unwrap_json_fence'] is True
        assert client.get('/tickets/1').json()['status'] == 'failed'
        decision = {'repair_id': candidate['id']}
        if drift == 'contract':
            monkeypatch.setattr(Workflow, 'checks', property(lambda workflow: workflow.spec.checks + '复核补充材料。'))
            alert, = client.get('/attention').raise_for_status().json()
            assert alert['readiness'] == 'awaiting_verification' and not alert['verification_ids']
            assert alert['historical_verification_ids'] == [observed['id']]
            assert client.put('/inbox/review-format', json=decision).status_code == 409
            route = f'/repairs/{candidate["id"]}/review-format-verification'
            verification = client.post(route, json=FIXTURE | {'expected_verdict': 'pass'}).raise_for_status().json()
            release = client.put('/inbox/review-format', json=decision).raise_for_status().json()
            assert release['evidence'] == [verification['id']]
            assert release['repair_id'] == candidate['id']
            ticket = client.get('/tickets/1').raise_for_status().json()
            assert (ticket['status'], ticket['attempts'], ticket['draft']) == ('failed', 1, '原始草稿')
            assert ticket['review_resume'] is None and len(calls) == len(prior) + 5
            return
        if drift == 'context':
            context = Workflow.context

            def changed_context(self, packet, memories):
                preferences, knowledge, provenance = context(self, packet, memories)
                return [*preferences, {'key': '偏好', 'value': '已更新', 'kind': 'style'}], knowledge, provenance

            monkeypatch.setattr(Workflow, 'context', changed_context)
        if model_only:
            (inbox / 'unrequested.md').write_text('未手动提交的新合成材料')
            client.post('/inbox/scan').raise_for_status()
            assert client.get('/tickets/2').raise_for_status().json()['status'] == 'observed'
        client.put('/inbox/review-format', json=decision).raise_for_status()
        if model_only:
            assert client.get('/inbox').raise_for_status().json()['enabled'] is False
        if pause_during_recovery:
            try:
                assert review_started.wait(3)
                client.post('/inbox/pause').raise_for_status()
                client.put('/inbox/policy', json=ENABLE | {'model_only': model_only}).raise_for_status()
            finally:
                release_review.set()
        if not drift and stage == 'Re-review':
            paused = wait_status(client, 1, 'budget_paused')
            assert paused['usage']['attempted_dispatches'] == 4
            assert client.post('/tickets/1/queue').status_code == 409
            client.post('/tickets/1/queue?extra_calls=1').raise_for_status()
        ticket = wait_status(client, 1, 'failed' if drift else 'ready')
        client.put('/inbox/review-format', json=decision).raise_for_status()
        assert ticket['attempts'] == 2
        assert ticket['draft'] == ticket['previous_attempts'][0]['draft'] == '原始草稿'
        assert ticket['revision'] == ('原始修订稿' if stage == 'Re-review' else None)
        if pause_during_recovery:
            assert '收件箱已暂停' in ticket['error']
            assert len(calls) == len(prior) + 5
            return
        if drift == 'context':
            assert '上下文已变化' in ticket['error']
            assert len(calls) == len(prior) + 4
            assert len(client.get('/repairs').json()) == 2
            return
        assert ticket['review_history'][-1]['attempt'] == 2
        assert ticket['review_history'][-1]['stage'] == stage
        assert len(calls) == len(prior) + 5
        attempt_two = ticket['usage']['calls'][-1]
        assert attempt_two['stage'] == stage and attempt_two['attempt'] == 2
        assert list(ticket['context_by_attempt'][-1]['stages']) == [stage]


@pytest.mark.parametrize(('invalid', 'issues'), [
    ('{"verdict":"pass","findings":["私密回复标记"]}', ['review_pass_has_findings']),
    ('{"verdict":"revise","findings":[]}', ['review_requires_findings']),
    ('{"verdict":"pass"}', ['missing']),
])
def test_repair_replay_failure_explains_next_proposal_without_raw_output(tmp_path, invalid, issues):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []
    replies = iter(['无效 JSON', '{"hint":"只返回 JSON。"}', invalid,
                    '{"hint":"按结论填写具体问题。"}',
                    '{"verdict":"revise","findings":["原文结果为失败。"]}'])

    async def runner(prompt):
        calls.append(prompt)
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        result = client.post('/repairs/review-format', json=FIXTURE).raise_for_status().json()
        assert result['status'] == 'needs_review'
        assert result['history'][0]['review_issues'] == issues
        assert len(calls) == 5
        payload = json.loads(calls[3].split('\n', 1)[1])
        assert payload['prior_failures'][0]['review_issues'] == issues
        assert payload['diagnosis'] == 'json_invalid'
        assert '私密回复标记' not in str(result)
        assert '私密回复标记' not in calls[3]
        assert client.get('/inbox/review-format').json()['active_repair_id'] is None

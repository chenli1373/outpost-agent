import json

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.runtime.context import ContextBudget
from test_v1 import AUTH, ENABLE, wait_status
from test_v2 import wait_evaluation
from test_v3 import PATCH, SCORE


BUDGET = ContextBudget(context_window=2389, output_reserve=512)
PASS = '{"verdict":"pass","findings":[]}'


def test_skill_repair_drops_oversized_diff_but_preserves_findings():
    import asyncio

    from personal_ai.agents.experience import draft_skill

    history = [{'error': '保留有效规则，删除冲突示例。'}]

    async def runner(prompt):
        assert BUDGET.fits(prompt)
        payload = json.loads(prompt[prompt.index('{"baseline":'):])
        assert payload['repair_history'] == history
        assert 'rejected_candidate_diff' not in payload
        return json.dumps({'original': '旧规则。', 'replacement': '新规则。'})

    candidate = asyncio.run(draft_skill(
        runner, '# 周报\n\n旧规则。', {'explicit_user_change': '使用新规则。'}, (),
        repair_history=history, budget=BUDGET, rejected_candidate_diff='重复示例。' * 4000))
    assert candidate == '# 周报\n\n新规则。'


def test_ticket_context_budget_preserves_core_and_unreviewed_draft(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    sent = []
    large_draft = 'x' * 3200

    async def runner(prompt):
        sent.append(prompt)
        if '独立审查 Agent' in prompt:
            return PASS
        return large_draft if 'Large output requested' in prompt else 'Small artifact'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03, context_budget=BUDGET),
                    headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'large.md').write_text('Evidence ' + '界' * 1400)
        blocked = wait_status(client, 1, 'needs_input')
        assert not sent and 'Execution: context limit' in blocked['error']
        optional = 'Research brief preference ' + 'Z' * 1780
        client.post('/memories', json={'key': 'brief', 'kind': 'preference', 'scope': 'global',
                                       'text': optional}).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()

        (inbox / 'draft.md').write_text('Keep the original evidence verbatim. Large output requested.')
        draft = wait_status(client, 2, 'needs_review')
        assert draft['draft'] == large_draft and draft['review'] is None
        assert 'Review: context limit' in draft['error'] and len(sent) == 1
        assert 'Keep the original evidence verbatim.' in sent[0] and optional not in sent[0]
        assert '必须满足以下要求：回答问题' in sent[0] and '固定 Skill' in sent[0]
        assert draft['context_by_attempt'][0]['memory_ids'] == []
        assert set(draft['context_by_attempt'][0]['stages']) == {'Execution'}


def test_blind_arms_share_trimmed_context_and_overflow_blocks_release(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    sent = []
    # Fit the ordinary review and history preflight while forcing shared-context trimming.
    blind_budget = ContextBudget(context_window=3200, output_reserve=512)
    monkeypatch.setattr('personal_ai.evaluation.secrets.randbelow', lambda _: 0)

    async def runner(prompt):
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            return json.dumps(PATCH)
        if '独立审查 Agent' in prompt:
            return PASS
        if 'Held-out project evidence' in prompt:
            sent.append(json.loads(prompt.split('输入数据：\n', 1)[1]))
            if PATCH['replacement'] in prompt:
                return 'x' * 3200
        return 'Small artifact'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03, context_budget=blind_budget),
                    headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        for ticket_id in (1, 2):
            (inbox / f'history-{ticket_id}.md').write_text(f'Historical evidence {ticket_id}')
            wait_status(client, ticket_id, 'ready')
            client.post(f'/tickets/{ticket_id}/feedback', json={
                'decision': 'accept', 'reason': '先给出来源日期'}).raise_for_status()
        trial = {'cases': [{'name': 'Unseen', 'packet': 'Held-out project evidence'},
                           {'name': 'Unseen 2', 'packet': 'More held-out evidence'}],
                 'regression_ticket_ids': [1, 2], 'allow_public_evaluation': True}
        version = client.post('/skills', json={'ticket_ids': [1], 'explicit_change': '先给出日期',
                              'allow_feedback_sharing': True, 'trial': trial}).raise_for_status().json()['id']
        for key, text in [('brief', 'Research brief preference ' + '界' * 1780),
                          ('research-brief', 'Keep the project research brief concise')]:
            client.post('/memories', json={'key': key, 'kind': 'preference', 'scope': 'global',
                                           'text': text}).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        evaluation = client.post(f'/skills/{version}/evaluation', json=trial).raise_for_status().json()
        failed = wait_evaluation(client, evaluation['id'], 'failed')
        assert 'Review: context limit' in failed['detail']
        assert failed['usage']['attempted_dispatches'] == 5 and 'calls' not in failed['usage']
        assert len(sent) == 2 and sent[0] == sent[1]
        assert [row['key'] for row in sent[0]['confirmed_context']] == ['research-brief']
        assert client.put(f"/evaluations/{evaluation['id']}/cases/1", json={'a': SCORE, 'b': SCORE}).status_code == 409
        assert client.put(f'/skills/{version}/decision', json={
            'decision': 'approve', 'evaluation_id': evaluation['id']}).status_code == 409

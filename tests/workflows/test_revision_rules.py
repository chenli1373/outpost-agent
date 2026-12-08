import asyncio
import json

import pytest

from personal_ai.application.skill_revision_service import run_skill_revision
from tests.workflows.test_weekly import weekly_revision_context, VALID_WEEKLY_DRAFT, validation_reply


@pytest.mark.parametrize('old_contract', [None, 'previous-rules'])
def test_old_verification_cannot_publish_without_current_rules(weekly_revision_context, old_contract):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = job['checkpoint'] | {
        'candidate': skills.get(job['parent'])['markdown'], 'repairs': 2,
        'validation_cases': [{'name': '草稿', 'condition': '摘要分点', 'delivery': '草稿'}],
        'samples': {'草稿': VALID_WEEKLY_DRAFT},
        'sample_reviews': {'草稿': {'verdict': 'pass', 'findings': []}}, 'verified': ['草稿'],
    }
    if old_contract is not None:
        checkpoint['validation_contract'] = old_contract
    revisions.save(job, checkpoint)
    job['checkpoint'] = checkpoint

    async def runner(prompt):
        pytest.fail('旧验证不得直接增加派发')

    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        saved = revisions.read(db, job['id'])
        usage = store.usage(db, 'skill_auto_revision', job['id'], reveal=True)
    assert saved['status'] == 'waiting'
    assert saved['diagnostic'] == 'validation_rules_changed'
    assert saved['checkpoint']['samples'] == checkpoint['samples']
    assert saved['checkpoint']['repairs'] == 2
    assert saved['published_version'] is None
    assert usage['attempted_dispatches'] == 0


def test_revalidation_archives_evidence_and_keeps_original_budget(weekly_revision_context):
    from personal_ai.workflows.weekly.revision import validation_contract

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    old = job['checkpoint'] | {
        'candidate': skills.get(job['parent'])['markdown'], 'repairs': 2,
        'validation_contract': 'previous-rules',
        'validation_cases': [{'name': '草稿', 'condition': '摘要分点', 'delivery': '草稿'}],
        'samples': {'草稿': '旧样稿'},
        'sample_reviews': {'草稿': {'verdict': 'pass', 'findings': []}}, 'verified': ['草稿'],
    }
    revisions.save(job, old, status='waiting', diagnostic='validation_rules_changed')
    for _ in range(3):
        call_id = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', '历史验证',
                                   budget=(job['id'], 'validation', 5), automatic=True)
        store.finish_call(call_id, 'completed', 10, 0)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            from personal_ai.workflows.weekly import CHECKS
            payload = json.loads(prompt.splitlines()[-1])
            if 'reference_catalog' in payload:
                quotes = [item['quote'] for item in payload['reference_catalog'].values() if item['source'] == 'workflow']
                assert all(quote in CHECKS for quote in quotes)
                assert ''.join(''.join(quotes).split()) == ''.join(CHECKS.split())
            else:
                assert payload['evidence']['approved_workflow_requirements'] == CHECKS
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '新草稿', 'condition': '摘要优先写结果', 'delivery': '草稿'},
            ]})
        if '独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        assert '独立的经验 Agent' not in prompt
        return VALID_WEEKLY_DRAFT

    revisions.resume(skills, scope, job['id'])
    current = revisions.claim(scope, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, current, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        paused = revisions.read(db, job['id'])
        usage = store.usage(db, 'skill_auto_revision', job['id'], reveal=True)
    assert paused['status'] == 'waiting' and paused['diagnostic'] == 'dispatch_budget_exhausted'
    assert len(calls) == 2 and usage['attempted_dispatches'] == 5
    checkpoint = paused['checkpoint']
    assert checkpoint['validation_contract'] == validation_contract()
    assert checkpoint['validation_history'][0]['samples'] == old['samples']
    assert checkpoint['validation_history'][0]['verified'] == ['草稿']
    assert checkpoint['verified'] == []
    assert checkpoint['repairs'] == 2 and checkpoint['candidate'] == old['candidate']
    assert revisions.validation_limit(checkpoint) == 5
    revisions.resume(skills, scope, job['id'], extra_calls=2)
    current = revisions.claim(scope, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, current, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        saved = revisions.read(db, job['id'])
        usage = store.usage(db, 'skill_auto_revision', job['id'], reveal=True)
    assert saved['status'] == 'published'
    assert saved['checkpoint']['repairs'] == 2
    assert saved['checkpoint']['verified'] == ['新草稿']
    assert usage['attempted_dispatches'] == 7 and len(calls) == 4
    assert len(saved['checkpoint']['validation_history']) == 1


@pytest.mark.parametrize('change_at', ['candidate', 'review'])
def test_rules_change_during_model_call_cannot_publish(weekly_revision_context, monkeypatch, change_at):
    import personal_ai.workflows.weekly.revision as rules

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    calls = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            stage = 'candidate'
            response = validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
        elif '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            stage = 'plan' if '验收规划 Agent' in prompt else 'consistency'
            response = validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要优先写结果', 'delivery': '草稿'},
            ]})
        elif '独立审查 Agent' in prompt:
            stage = 'review'
            response = '{"verdict":"pass","findings":[]}'
        else:
            stage, response = 'sample', VALID_WEEKLY_DRAFT
        calls.append(stage)
        if stage == change_at:
            monkeypatch.setattr(rules, 'CHECKS', rules.CHECKS + '模拟验证规则版本变化。')
        return response

    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        saved = revisions.read(db, job['id'])
    assert saved['status'] == 'waiting' and saved['diagnostic'] == 'validation_rules_changed'
    assert saved['published_version'] is None
    assert len(calls) == (2 if change_at == 'candidate' else 5)
    assert skills.project_binding(scope, project) is None

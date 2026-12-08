"""候选独立审查的证据保留，不代替真实模型验收。"""
import asyncio
from hashlib import sha256
import json

import pytest

from personal_ai.agents.experience import (
    SkillClarificationRequired, SkillConsistencyConflict, SkillReviewFormatError, review_skill_revision,
)
from personal_ai.application.skill_revision_service import run_skill_revision
from test_weekly import VALID_WEEKLY_DRAFT, coverage_or_no_change, weekly_revision_context


@pytest.mark.parametrize(('verdict', 'error'), [
    ('pass', None), ('revise', SkillConsistencyConflict), ('clarify', SkillClarificationRequired),
])
def test_structured_review_is_recorded_before_return_or_rejection(verdict, error):
    records = []
    findings = [] if verdict == 'pass' else ['规则冲突定位。' * 450]

    async def runner(prompt):
        return json.dumps({'verdict': verdict, 'findings': findings}, ensure_ascii=False)

    request = review_skill_revision(runner, '基线', '候选', {}, on_review=records.append)
    if error:
        with pytest.raises(error):
            asyncio.run(request)
    else:
        assert asyncio.run(request) == []
    assert len(records) == 1
    assert records[0]['verdict'] == verdict and records[0]['findings'] == findings


def test_invalid_response_does_not_create_review_evidence():
    records = []

    async def runner(prompt):
        return '无效返回'

    with pytest.raises(SkillReviewFormatError):
        asyncio.run(review_skill_revision(runner, '基线', '候选', {}, on_review=records.append))
    assert records == []


@pytest.mark.parametrize('restart', [False, True])
def test_rejected_and_published_candidate_reviews_remain_bound_and_exported(weekly_revision_context, monkeypatch, restart):
    from personal_ai.artifacts.exports import export_skill_revision
    from pathlib import Path

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    review_count = 0

    async def runner(prompt):
        nonlocal review_count
        if '验收规划 Agent' in prompt:
            return coverage_or_no_change(prompt)
        if '独立的经验 Agent' in prompt:
            replacement = '每点单独成行，写清结果。' if review_count == 0 else '每点单独成行，优先写结果。'
            return json.dumps({'original': '每点单独成行。', 'replacement': replacement})
        if '一致性审查 Agent' in prompt:
            review_count += 1
            return json.dumps({'verdict': 'revise' if review_count == 1 else 'pass',
                               'findings': ['结果须优先。'] if review_count == 1 else []})
        if '独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return VALID_WEEKLY_DRAFT

    class Crash(BaseException):
        pass

    original_save = revisions.save

    def stop_after_review(current, state, **kwargs):
        original_save(current, state, **kwargs)
        if state.get('consistency_review', {}).get('assessment', {}).get('verdict') == 'pass':
            raise Crash

    if restart:
        monkeypatch.setattr(revisions, 'save', stop_after_review)
        with pytest.raises(Crash):
            asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
        from personal_ai.skills.auto_revision import AutoRevisions
        revisions = AutoRevisions(store)
        job = revisions.claim(scope, 'test')
        assert job is not None
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    assert review_count == 2
    result = revisions.status(skills, scope, job['id'], include_artifacts=True)
    assert result['status'] == 'published'
    artifacts = result['artifacts']
    rejected, = [entry for entry in artifacts['validation_history'] if entry.get('reason') == 'candidate_revision']
    for snapshot, verdict in ((artifacts, 'pass'), (rejected, 'revise')):
        review = snapshot['consistency_review']
        assert review['assessment']['verdict'] == verdict
        assert review['candidate_digest'] == sha256(snapshot['candidate'].encode()).hexdigest()
        assert review['plan_digest'] == sha256(json.dumps(snapshot['validation_plan'], ensure_ascii=False,
                                                        sort_keys=True).encode()).hexdigest()
    assert artifacts['consistency_review']['candidate_digest'] != rejected['consistency_review']['candidate_digest']
    output = export_skill_revision(result, Path(scope).parent / 'exports')
    assert json.loads((output / 'candidate-review.json').read_text()) == artifacts['consistency_review']
    assert json.loads((output / 'revision.json').read_text())['artifacts']['validation_history'] == artifacts['validation_history']


def test_reviewer_deduplicates_plan_quotes_losslessly_without_mutating_frozen_evidence():
    from copy import deepcopy
    reference = {'source': 'workflow', 'quote': '必须保留的批准规则。' * 30}
    plan = {'inputs_sha256': 'frozen-input', 'assertions': [
        {'name': f'要求{index}', 'condition': f'核对{index}', 'delivery': '草稿', 'sources': [reference]}
        for index in range(8)]}
    evidence = {'frozen_validation_plan': plan, 'explicit_user_change': ['原始反馈']}
    before = deepcopy(evidence)
    async def runner(prompt):
        assert '等义改写、调整顺序、归属清楚的合写和不影响使用的排版可接受' in prompt
        assert '明确的验收要求照常核对' in prompt
        payload = json.loads(prompt.splitlines()[-1])
        view = payload['evidence']['frozen_validation_plan']
        references = view['reference_catalog']
        assert len(references) == 1 and next(iter(references.values())) == reference
        recovered = {key: value for key, value in view.items() if key != 'reference_catalog'}
        recovered['assertions'] = [{**item, 'sources': [references[key] for key in item['sources']]}
                                   for item in view['assertions']]
        assert recovered == plan
        assert len(json.dumps(view, ensure_ascii=False).encode()) < len(json.dumps(plan, ensure_ascii=False).encode())
        assert 'omitted_chars' not in prompt
        return '{"verdict":"pass","findings":[],"validation_cases":[]}'
    asyncio.run(review_skill_revision(runner, '基线', '候选', evidence, validation_plan=plan, presentation_only=True))
    assert evidence == before


def test_full_baseline_and_candidate_are_kept_when_redundant_diff_exceeds_budget():
    from personal_ai.runtime.context import ContextBudget
    baseline, candidate = '旧' * 1000, '新' * 1000
    async def runner(prompt):
        payload = json.loads(prompt.splitlines()[-1])
        assert payload['baseline'] == baseline and payload['candidate'] == candidate
        assert 'diff' not in payload
        assert 'omitted_chars' not in prompt
        return '{"verdict":"pass","findings":[],"validation_cases":[]}'
    asyncio.run(review_skill_revision(runner, baseline, candidate, {}, budget=ContextBudget(6350, 1000)))

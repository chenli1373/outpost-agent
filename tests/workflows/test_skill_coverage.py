"""覆盖核查的边界测试；不作为真实模型质量证据。"""
import asyncio
import json

import pytest

from personal_ai.agents.experience import SkillReviewFormatError, review_skill_coverage
from personal_ai.application.skill_revision_service import run_skill_revision
from personal_ai.skills.auto_revision import AutoRevisions
from test_weekly import validation_reply, weekly_revision_context, coverage_or_no_change, freeze_validation_state


@pytest.mark.parametrize('case', ['valid', 'foreign_quote', 'missing_feedback', 'bad_index', 'empty_reason', 'bad_json'])
def test_coverage_review_requires_real_quotes_for_every_feedback(case):
    result = {'verdict': 'pass', 'findings': [], 'coverage': [
        {'feedback_index': 0, 'quote': '摘要用列表。', 'explanation': '原文规定了列表。'},
        {'feedback_index': 1, 'quote': '只生成草稿。', 'explanation': '原文限定了交付范围。'}]}
    if case == 'foreign_quote':
        result['coverage'][0]['quote'] = '不是基线的引用'
    elif case == 'missing_feedback':
        result['coverage'].pop()
    elif case == 'bad_index':
        result['coverage'][0]['feedback_index'] = 4
    elif case == 'empty_reason':
        result['coverage'][0]['explanation'] = ' '

    async def runner(prompt):
        assert '仅以 baseline 实际正文' in prompt
        return 'broken' if case == 'bad_json' else validation_reply(prompt, result)

    task = review_skill_coverage(runner, '摘要用列表。只生成草稿。', ['摘要使用列表', '不生成正式稿'])
    if case == 'valid':
        assert asyncio.run(task)['verdict'] == 'pass'
    else:
        with pytest.raises(SkillReviewFormatError, match='覆盖核查结果格式无效'):
            asyncio.run(task)


@pytest.mark.parametrize('reference', ['R2', 'R999'])
def test_coverage_review_restores_numbered_quotes_from_frozen_baseline(reference):
    async def runner(prompt):
        payload = json.loads(prompt.splitlines()[-1])
        assert payload['baseline_reference_catalog'] == {'R1': '# Skill', 'R2': '摘要用列表。'}
        return json.dumps({'verdict': 'pass', 'findings': [], 'coverage': [
            {'feedback_index': 0, 'quote': reference, 'explanation': '基线规定使用列表。'}]})

    task = review_skill_coverage(runner, '# Skill\n\n摘要用列表。', ['摘要分点写。'], use_quote_catalog=True)
    if reference == 'R2':
        assert asyncio.run(task)['coverage'][0]['quote'] == '摘要用列表。'
    else:
        with pytest.raises(SkillReviewFormatError, match='覆盖引用必须精确来自基线'):
            asyncio.run(task)


def test_rejected_no_change_is_repaired_with_same_three_round_limit(weekly_revision_context):
    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '覆盖核查 Agent' in prompt:
            return validation_reply(prompt, {'verdict': 'revise', 'findings': ['基线未规定优先写结果。'], 'coverage': []})
        return coverage_or_no_change(prompt)

    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        result = revisions.read(db, queued['id'])
        assert result['status'] == 'failed'
        assert result['checkpoint']['repairs'] == 3
        assert len(result['checkpoint']['history']) == 3
        assert all(item['coverage_review']['verdict'] == 'revise' for item in result['checkpoint']['history'])
        assert store.usage(db, 'skill_auto_revision', queued['id'], reveal=False)['attempted_dispatches'] == 9
    assert len(calls) == 9
    assert skills.project_binding(scope, project) is None


@pytest.mark.parametrize('failure', ['budget', 'format', 'quote'])
def test_no_change_review_resume_keeps_proposal_and_dispatches(weekly_revision_context, failure):
    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=2 if failure == 'budget' else 4)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要使用列表。', 1)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if failure == 'format' and len(calls) == 3:
            return '{"verdict":"pass","findings":[],"coverage":[]}'
        if failure == 'quote' and len(calls) in (3, 4):
            payload = json.loads(prompt.splitlines()[-1])
            catalog = payload.get('baseline_reference_catalog')
            assert bool(catalog) == (len(calls) == 4)
            quote = next(iter(catalog)) if catalog else '虚构的原文引用'
            return json.dumps({'verdict': 'pass', 'findings': [], 'coverage': [
                {'feedback_index': 0, 'quote': quote, 'explanation': '测试引用'}]})
        return coverage_or_no_change(prompt)

    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        waiting = revisions.read(db, queued['id'])
    assert waiting['status'] == 'waiting'
    assert waiting['checkpoint']['no_change_proposed'] is True
    assert waiting['checkpoint'].get('repairs', 0) == 0
    assert waiting['diagnostic'] == {
        'budget': 'daily_dispatch_budget_exhausted',
        'format': 'Skill 覆盖核查结果格式无效（通过时必须提供每条反馈的基线覆盖引用）',
        'quote': 'Skill 覆盖核查结果格式无效（覆盖引用必须精确来自基线，反馈编号必须有效）',
    }[failure]
    store.set_auto(scope, True, daily_limit=4)
    restarted = AutoRevisions(store)
    restarted.resume(skills, scope, queued['id'])
    asyncio.run(run_skill_revision(store, restarted, skills, restarted.claim(scope, 'test'),
                                   resolve_runner=lambda _: (runner, 'test')))
    result = restarted.status(skills, scope, queued['id'], include_artifacts=True)
    assert result['status'] == 'no_change'
    assert result['usage']['attempted_dispatches'] == (3 if failure == 'budget' else 4)
    assert sum('独立的经验 Agent' in prompt for prompt in calls) == 1
    assert result['artifacts']['coverage_review']['coverage']
    assert result['artifacts']['coverage_review_error'] is None
    from personal_ai.artifacts.exports import export_skill_revision
    from pathlib import Path
    exported = export_skill_revision(result, Path(scope).parent / 'exports')
    evidence = json.loads((exported / 'revision.json').read_text())
    assert evidence['artifacts']['coverage_review'] == result['artifacts']['coverage_review']
    assert (exported / 'coverage-baseline.md').read_text() == result['artifacts']['coverage_baseline']
    assert '无需修改的独立覆盖核查' in (exported / 'README.md').read_text()


def test_saved_coverage_review_finishes_after_restart_without_more_budget(weekly_revision_context, monkeypatch):
    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=3)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要使用列表。', 1)
    original_save = revisions.save
    calls = []

    class Crash(BaseException):
        pass

    def crash_after_review(job, checkpoint, **kwargs):
        original_save(job, checkpoint, **kwargs)
        if 'coverage_review' in checkpoint:
            raise Crash()

    async def runner(prompt):
        calls.append(prompt)
        return coverage_or_no_change(prompt)

    monkeypatch.setattr(revisions, 'save', crash_after_review)
    with pytest.raises(Crash):
        asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                       resolve_runner=lambda _: (runner, 'test')))
    restarted = AutoRevisions(store)
    job = restarted.claim(scope, 'test')
    assert job is not None
    asyncio.run(run_skill_revision(store, restarted, skills, job, resolve_runner=lambda _: (runner, 'test')))
    result = restarted.status(skills, scope, queued['id'])
    assert result['status'] == 'no_change'
    assert result['usage']['attempted_dispatches'] == len(calls) == 3


def test_ambiguous_coverage_requires_clarification_not_repeated_review(weekly_revision_context):
    from personal_ai.persistence.database import StateConflict

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后按那个格式。', 1)

    async def runner(prompt):
        if '覆盖核查 Agent' in prompt:
            return validation_reply(prompt, {'verdict': 'missing_evidence', 'findings': ['请明确所指格式。']})
        return coverage_or_no_change(prompt)

    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        waiting = revisions.read(db, queued['id'])
    assert waiting['status'] == 'waiting' and waiting['checkpoint']['clarification_required']
    with pytest.raises(StateConflict, match='澄清后的长期反馈'):
        revisions.resume(skills, scope, queued['id'])


def test_coverage_uses_frozen_review_role_and_preserves_terminal_dedup(weekly_revision_context):
    store, skills, revisions, scope, project = weekly_revision_context
    plan = {'roles': {'candidate': {'name': 'candidate'}, 'review': {'name': 'review'}}}
    feedback = '以后摘要使用列表。'
    queued = revisions.enqueue(skills, scope, project, 'test', feedback, 1, model_plan=plan)
    calls = []

    def resolve(selection):
        identity = selection['name'] if selection else 'default'

        async def runner(prompt):
            calls.append(identity)
            if '覆盖核查 Agent' in prompt:
                assert identity == 'review'
            return coverage_or_no_change(prompt)
        return runner, identity

    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'), resolve_runner=resolve))
    repeated = revisions.enqueue(skills, scope, project, 'test', feedback, 1, model_plan=plan)
    assert repeated['id'] == queued['id'] and repeated['status'] == 'no_change'
    assert calls == ['review', 'candidate', 'review']
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_auto_revisions').fetchone()[0] == 1
        assert store.usage(db, 'skill_auto_revision', queued['id'], reveal=False)['attempted_dispatches'] == 3


@pytest.fixture
def legacy_no_change(weekly_revision_context):
    from hashlib import sha256

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要使用列表。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'sample_digest': sha256('已验收材料 1'.encode()).hexdigest(),
                  'validation_contract': '历史契约', 'repairs': 1, 'history': [{'error': '原诊断'}]}
    call = store.start_call('skill_auto_revision', queued['id'], 1, '', 'test', 'Skill candidate',
                            budget=(queued['id'], 'validation', 3), automatic=True)
    store.finish_call(call, 'completed', 10, 0)
    revisions.save(job, checkpoint, status='no_change', diagnostic='covered_by_baseline')
    return (*weekly_revision_context, queued['id'])


def test_explicit_legacy_recheck_keeps_id_history_budget_and_skips_candidate(legacy_no_change):
    store, skills, revisions, scope, project, number = legacy_no_change
    resumed = revisions.resume(skills, scope, number, recheck=True, service_model='test')
    assert resumed['id'] == number and resumed['generation'] == 2
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        assert '独立的 Skill 覆盖核查 Agent' in prompt
        return coverage_or_no_change(prompt)

    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=lambda _: (runner, 'test')))
    result = revisions.status(skills, scope, number, include_artifacts=True)
    assert result['status'] == 'no_change'
    assert result['repair_rounds']['used'] == 1
    assert result['usage']['attempted_dispatches'] == 2
    assert result['artifacts']['history'] == [{'error': '原诊断'}]
    assert result['artifacts']['decision_history'][0]['status'] == 'no_change'
    assert result['artifacts']['decision_history'][0]['checkpoint']['validation_contract'] == '历史契约'
    assert len(calls) == 1


@pytest.mark.parametrize('blocker', ['failed', 'published', 'reviewed', 'exhausted', 'paused',
                                    'policy', 'model', 'sample', 'budget', 'extra', 'pending'])
def test_legacy_recheck_rejects_changed_or_exhausted_conditions(legacy_no_change, blocker):
    from personal_ai.persistence.database import StateConflict

    store, skills, revisions, scope, project, number = legacy_no_change
    with store.session() as db:
        job = revisions.read(db, number)
        checkpoint = dict(job['checkpoint'])
        if blocker in ('failed', 'published'):
            db.execute('UPDATE skill_auto_revisions SET status=? WHERE id=?', (blocker, number))
        elif blocker in ('reviewed', 'exhausted'):
            checkpoint.update({'coverage_review': {'verdict': 'pass'}} if blocker == 'reviewed' else {'repairs': 3})
            db.execute('UPDATE skill_auto_revisions SET checkpoint=? WHERE id=?', (json.dumps(checkpoint), number))
        elif blocker == 'sample':
            db.execute("UPDATE tickets SET input='材料已变' WHERE id=1")
    if blocker == 'paused':
        store.set_auto(scope, False)
    elif blocker == 'policy':
        revisions.configure(scope, project, 'project-weekly-v1', False)
    elif blocker == 'budget':
        store.set_auto(scope, True, daily_limit=1)
    elif blocker == 'pending':
        revisions.enqueue(skills, scope, project, 'test', '真实的新反馈用于状态测试', 2)
    with store.session() as db:
        before = revisions.read(db, number)
    with pytest.raises(StateConflict):
        revisions.resume(skills, scope, number, recheck=True, extra_calls=1 if blocker == 'extra' else 0,
                         service_model='other' if blocker == 'model' else 'test')
    with store.session() as db:
        assert revisions.read(db, number) == before
        assert store.usage(db, 'skill_auto_revision', number, reveal=False)['attempted_dispatches'] == 1


def test_coverage_schema_does_not_advertise_unvalidated_document_evidence():
    from personal_ai.agents.experience import SkillCoverageReview

    schema = SkillCoverageReview.model_json_schema()
    assert set(schema['properties']) == {'verdict', 'findings', 'coverage'}
    assert 'FindingEvidence' not in schema.get('$defs', {})


def test_coverage_rejects_unrelated_evidence_instead_of_accepting_fake_hashes():
    async def runner(_):
        return json.dumps({'verdict': 'revise', 'findings': ['原规则冲突'], 'coverage': [], 'evidence': []})

    with pytest.raises(SkillReviewFormatError, match='extra_forbidden'):
        asyncio.run(review_skill_coverage(runner, '摘要用列表。', ['摘要分点写。']))


def test_consistency_prompt_declares_validation_case_limits_and_required_pass_cases():
    from personal_ai.agents.experience import review_skill_revision

    async def runner(prompt):
        line = next(line for line in prompt.splitlines() if line.startswith('完整响应结构与长度限制如下，必须满足：'))
        schema = json.loads(line.split('：', 1)[1])
        assert schema['properties']['validation_cases']['maxItems'] == 8
        assert schema['$defs']['SkillValidationCase']['properties']['condition']['maxLength'] == 400
        assert schema['allOf'][0]['then']['properties']['validation_cases']['minItems'] == 1
        return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
            {'name': '草稿', 'condition': '核对格式', 'delivery': '草稿'}]})

    result = asyncio.run(review_skill_revision(runner, '摘要列表', '摘要分点', {}, presentation_only=True))
    assert len(result) == 1


def test_sample_review_contains_feedback_once_in_authoritative_rules():
    from personal_ai.workflows.weekly.revision import validate_weekly_revision
    from test_weekly import VALID_WEEKLY_DRAFT

    feedback = ['明确反馈唯一哨兵：摘要分点。']
    state = {'candidate': '# 候选', 'validation_cases': [
        {'name': '草稿', 'condition': '摘要分点', 'delivery': '草稿'}],
        'samples': {'草稿': VALID_WEEKLY_DRAFT}}
    freeze_validation_state(state, '基线', feedback)

    async def call(stage, prompt):
        assert stage == 'Weekly validation review'
        assert prompt.count(feedback[0]) == 1
        data = json.loads(prompt.strip().splitlines()[-1])
        assert '用户反馈' not in data
        assert feedback[0] in '\n'.join(row['text'] for row in data['evidence_sources']['rules']['lines'])
        return '{"verdict":"pass","findings":[]}'

    assert asyncio.run(validate_weekly_revision(call, '基线', feedback, '原记录', state, lambda _: None,
                                                candidate_budget=None, review_budget=None)) == ('pass', [])


@pytest.mark.parametrize('change', ['sample', 'model'])
def test_newline_equivalent_feedback_preserves_repair_history_when_refrozen(weekly_revision_context, change):
    store, skills, revisions, scope, project = weekly_revision_context
    original = '摘要分点写。\n'
    revisions.enqueue(skills, scope, project, 'test', original, 1)
    job = revisions.claim(scope, 'test')
    repairs = {'repairs': 2, 'history': [{'error': '历史问题'}], 'previous_planned_calls': 5}
    revisions.save(job, job['checkpoint'] | repairs, status='waiting')
    call = store.start_call('skill_auto_revision', job['id'], 3, '', 'test', 'Skill candidate', automatic=True)
    store.finish_call(call, 'completed', 10, 0)
    plan = {'roles': {'sample': {'model': 'changed'}}} if change == 'model' else None
    result = revisions.enqueue(skills, scope, project, 'test', original.rstrip(),
                               2 if change == 'sample' else 1, model_plan=plan)
    assert result['id'] == job['id'] and result['generation'] == job['generation'] + 1
    assert result['feedback'] == [original]
    for key, value in repairs.items():
        assert result['checkpoint'][key] == value
    with store.session() as db:
        assert store.usage(db, 'skill_auto_revision', job['id'], reveal=False)['attempted_dispatches'] == 1


@pytest.mark.parametrize('feedback', ['摘要  分点', '摘要\n分点', ' 摘要 分点'])
def test_feedback_dedup_preserves_meaningful_body_whitespace(weekly_revision_context, feedback):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要 分点', 1)
    job = revisions.claim(scope, 'test')
    revisions.save(job, job['checkpoint'], status='no_change', diagnostic='covered_by_baseline')
    result = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    assert result['id'] != job['id'] and result['feedback'] == [feedback]


def test_context_failure_records_only_sizes_and_clears_on_successful_dispatch(weekly_revision_context, monkeypatch):
    from personal_ai.runtime.context.limits import ContextBudget

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '摘要分点', 1)
    calls = []
    request = '私密正文' * 1000

    async def validation(call, *args, **kwargs):
        await call('Skill candidate', request)
        return 'missing_evidence', ['缺少测试材料']

    async def runner(prompt):
        calls.append(prompt)
        return '测试结果'

    monkeypatch.setattr('personal_ai.application.skill_revision_service.validate_weekly_revision', validation)
    resolver = lambda _: (runner, 'test')
    budget = ContextBudget(3000, 1000)
    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=resolver, context_budget=budget))
    status = revisions.status(skills, scope, queued['id'], include_artifacts=True)
    assert status['diagnostic'] == 'ContextLimit'
    assert status['context_limit'] == {'stage': 'Skill candidate', 'prompt_bytes': len(request.encode()),
                                       'input_budget_bytes': 976, 'context_window': 3000, 'output_reserve': 1000,
                                       'estimate': 'utf8_byte_upper_bound'}
    assert '私密正文' not in json.dumps(status, ensure_ascii=False)
    assert status['usage']['attempted_dispatches'] == 0 and calls == []
    revisions.resume(skills, scope, queued['id'])
    request = '核对'
    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=resolver, context_budget=budget))
    status = revisions.status(skills, scope, queued['id'])
    assert 'context_limit' not in status
    assert status['usage']['attempted_dispatches'] == 1 and calls == ['核对']


@pytest.mark.parametrize(('status', 'diagnostic', 'repairs', 'clarify', 'category'), [
    ('queued', None, 0, False, 'in_progress'),
    ('no_change', 'covered_by_baseline', 0, False, 'finished'),
    ('waiting', 'ContextLimit', 3, False, 'external_condition'),
    ('waiting', 'provider_http_500', 0, False, 'external_condition'),
    ('waiting', 'provider_http_502', 0, False, 'external_condition'),
    ('waiting', 'provider_http_503', 0, False, 'external_condition'),
    ('waiting', 'provider_http_504', 0, False, 'external_condition'),
    ('waiting', 'sample_required', 0, False, 'input_required'),
    ('waiting', '项目当前生效 Skill 已变化', 0, False, 'input_required'),
    ('waiting', '样稿原始材料已变化，请重新提交验证材料', 0, False, 'input_required'),
    ('waiting', 'authorization_changed', 0, False, 'external_condition'),
    ('waiting', '私密诊断', 0, True, 'input_required'),
    ('failed', '私密诊断', 3, False, 'manual_review'),
    ('waiting', '私密诊断', 0, False, 'unclassified'),
    ('failed', '私密诊断', 0, False, 'unclassified'),
])
def test_revision_diagnosis_is_read_only_scoped_and_does_not_expose_artifacts(
        weekly_revision_context, status, diagnostic, repairs, clarify, category):
    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '私密反馈', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = job['checkpoint'] | {'stage': 'Skill candidate', 'repairs': repairs,
                                      'clarification_required': clarify, 'candidate': '私密候选',
                                      'samples': {'草稿': '私密样稿'}}
    revisions.save(job, checkpoint, status=status, diagnostic=diagnostic)
    with store.session() as db:
        before = revisions.read(db, queued['id'])
    result = revisions.diagnose(skills, scope, queued['id'], service_model='test')
    assert result['category'] == category
    assert result['automatic_repairs_exhausted'] == (repairs == 3)
    assert result['harness_entry_available'] is False
    assert result['suggested_layer'] == ('skill' if category == 'skill_stage_failure' else None)
    assert '私密' not in json.dumps(result, ensure_ascii=False)
    assert result['usage']['attempted_dispatches'] == 0
    assert result['authorization']['source_enabled'] and result['authorization']['project_enabled']
    if diagnostic in {'provider_http_500', 'provider_http_502', 'provider_http_503', 'provider_http_504'}:
        item, = revisions.attention(skills, scope, service_model='test')
        assert item['model_retry_budget'] == result['validation_budget']
    with pytest.raises(KeyError):
        revisions.diagnose(skills, scope + '-other', queued['id'])
    with store.session() as db:
        assert revisions.read(db, queued['id']) == before


def test_revision_diagnosis_reports_paused_authorization_and_model_mismatch(weekly_revision_context):
    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '反馈', 1)
    store.set_auto(scope, False)
    revisions.configure(scope, project, 'project-weekly-v1', False)
    result = revisions.diagnose(skills, scope, queued['id'], service_model='different')
    assert result['authorization'] == {'source_enabled': False, 'project_enabled': False,
                                       'service_model_matches': False, 'role_models_match': True}


@pytest.mark.parametrize('status, verdict, accepted', [
    ('covered', 'pass', True), ('gap', 'pass', False), (None, 'pass', False),
    ('uncertain', 'pass', False), ('gap', 'revise', True),
])
def test_classified_coverage_cannot_pass_with_missing_or_uncovered_evidence(status, verdict, accepted):
    item = {'feedback_index': 0, 'quote': '状态：待校准。', 'explanation': '已核对原文。'}
    if status is not None:
        item['status'] = status

    async def runner(prompt):
        assert '先逐项核对，再汇总 verdict' in prompt
        return json.dumps({'verdict': verdict, 'findings': [] if verdict == 'pass' else ['旧状态仍在正文'],
                           'coverage': [item]})

    check = review_skill_coverage(runner, '状态：待校准。', ['从当前材料核实状态'], classify_coverage=True)
    if accepted:
        assert asyncio.run(check)['verdict'] == verdict
    else:
        with pytest.raises(SkillReviewFormatError, match='覆盖核查结果格式无效'):
            asyncio.run(check)

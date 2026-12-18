"""故障路由的工程测试，不触发真实模型或第二层修复。"""
import asyncio

import pytest
from pydantic import BaseModel, ValidationError

from personal_ai.adapters.pi.runner import WorkerError
from personal_ai.agents.experience import (SkillClarificationRequired, SkillConsistencyConflict,
                                           SkillPatchError, SkillReviewFormatError)
from personal_ai.application.skill_revision_service import run_skill_revision
from personal_ai.persistence.database import DispatchBudgetReached, StateConflict
from personal_ai.runtime.context import ContextLimit
from test_weekly import weekly_revision_context


def invalid_internal_value():
    class Internal(BaseModel):
        value: int
    try:
        Internal(value='私密数据')
    except ValidationError as error:
        return error


@pytest.mark.parametrize(('error', 'kind', 'category', 'status', 'layer'), [
    (KeyError('私密键'), 'harness', 'harness_failure', 'waiting', 'harness'),
    (invalid_internal_value(), 'harness', 'harness_failure', 'waiting', 'harness'),
    (RuntimeError('私密异常'), 'harness', 'harness_failure', 'failed', 'harness'),
    (StateConflict('私密状态冲突'), 'state', 'state_conflict', 'waiting', None),
    (ContextLimit('私密输入'), 'external', 'external_condition', 'waiting', None),
    (WorkerError('私密错误'), 'external', 'external_condition', 'waiting', None),
    (DispatchBudgetReached('dispatch_budget_exhausted', '私密阶段'), 'external', 'external_condition', 'waiting', None),
    (SkillClarificationRequired('私密反馈歧义'), 'input', 'input_required', 'waiting', None),
    (SkillReviewFormatError('私密审查返回'), 'protocol', 'protocol_failure', 'waiting', None),
])
def test_known_exception_type_controls_route_without_exposing_message(
        weekly_revision_context, monkeypatch, error, kind, category, status, layer):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')

    async def validation(call, baseline, feedback, packet, state, save, **kwargs):
        state['stage'] = 'Skill consistency review'
        raise error

    async def runner(_):
        pytest.fail('分类故障不能新增模型派发')

    monkeypatch.setattr('personal_ai.application.skill_revision_service.validate_weekly_revision', validation)
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    saved = revisions.status(skills, scope, job['id'])
    assert saved['status'] == status and saved['failure_kind'] == kind
    diagnosis = revisions.diagnose(skills, scope, job['id'])
    assert diagnosis['category'] == category and diagnosis['suggested_layer'] == layer
    assert diagnosis['harness_entry_available'] is False
    assert '私密' not in str(diagnosis)
    assert diagnosis['usage']['attempted_dispatches'] == 0
    assert diagnosis['repair_rounds']['used'] == 0
    assert revisions.status(skills, scope, job['id']) == saved


@pytest.mark.parametrize(('error_type', 'kind'), [(SkillPatchError, 'candidate'), (SkillConsistencyConflict, 'skill')])
def test_candidate_and_rule_failures_keep_one_shared_repair_limit(weekly_revision_context, monkeypatch, error_type, kind):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    attempts = []

    async def validation(call, baseline, feedback, packet, state, save, **kwargs):
        state['stage'] = 'Skill candidate'
        attempts.append(state.get('repairs', 0))
        raise error_type('仅用于验证分类与累计上限')

    async def runner(_):
        pytest.fail('本工程用例不调用模型')

    monkeypatch.setattr('personal_ai.application.skill_revision_service.validate_weekly_revision', validation)
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    saved = revisions.status(skills, scope, job['id'], include_artifacts=True)
    assert saved['status'] == 'failed' and saved['failure_kind'] == kind
    assert attempts == [0, 1, 2, 3]
    assert len(saved['artifacts']['history']) == 3
    assert all(entry['failure_kind'] == kind for entry in saved['artifacts']['history'])
    assert revisions.diagnose(skills, scope, job['id'])['category'] == 'manual_review'


@pytest.mark.parametrize(('kind', 'category', 'layer'), [
    ('candidate', 'candidate_failure', None), ('skill', 'skill_rule_failure', 'skill'),
    ('execution', 'execution_failure', None), ('protocol', 'protocol_failure', None),
    ('external', 'external_condition', None), ('state', 'state_conflict', None),
    ('input', 'input_required', None), ('harness', 'harness_failure', 'harness'),
    (None, 'unclassified', None), ('unknown', 'unclassified', None),
])
def test_route_uses_recorded_kind_instead_of_stage_name(weekly_revision_context, kind, category, layer):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = job['checkpoint'] | {'stage': 'Skill candidate'}
    if kind is not None:
        checkpoint['failure_kind'] = kind
    revisions.save(job, checkpoint, status='waiting', diagnostic='私密异常详情')
    result = revisions.diagnose(skills, scope, job['id'])
    assert (result['category'], result['suggested_layer']) == (category, layer)
    assert result['harness_entry_available'] is False and '私密' not in str(result)


@pytest.mark.parametrize(('diagnostic', 'rounds', 'category'), [
    ('ContextLimit', 0, 'external_condition'), ('私密错误', 3, 'manual_review'),
])
def test_recorded_harness_fault_does_not_override_existing_gates(weekly_revision_context, diagnostic, rounds, category):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    revisions.save(job, {'failure_kind': 'harness', 'repairs': rounds}, status='waiting', diagnostic=diagnostic)
    result = revisions.diagnose(skills, scope, job['id'])
    assert result['category'] == category and result['suggested_layer'] is None
    assert result['automatic_repairs_exhausted'] == (rounds == 3)


def test_same_rejected_candidate_and_findings_stop_early(weekly_revision_context, monkeypatch):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    attempts = []

    async def validate(call, baseline, feedback, packet, state, save, **kwargs):
        state.update(stage='Skill candidate', candidate='same proposal')
        attempts.append(state.get('repairs', 0))
        raise SkillPatchError('same finding')

    async def runner(_):
        pytest.fail('unexpected model call')

    monkeypatch.setattr('personal_ai.application.skill_revision_service.validate_weekly_revision', validate)
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    saved = revisions.status(skills, scope, job['id'], include_artifacts=True)
    assert attempts == [0, 1]
    assert saved['status'] == 'failed' and saved['diagnostic'] == 'repeated_invalid_proposal'

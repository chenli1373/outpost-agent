"""工程验证冻结计划与产物复用；不代表真实模型验收。"""

import asyncio
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from personal_ai.agents.experience import SkillClarificationRequired, SkillReviewFormatError, plan_skill_validation
from personal_ai.persistence.database import StateConflict
from personal_ai.workflows.weekly.revision import validate_weekly_revision
from personal_ai.workflows.weekly.validation_plan import compile_validation_plan
from test_weekly import VALID_WEEKLY_DRAFT, weekly_revision_context, validation_reply


def assertion(name, *, delivery='草稿', group=None):
    return {'name': name, 'condition': name, 'delivery': delivery, 'execution_group': group}


def test_only_explicit_compatible_groups_share_execution_and_keep_every_requirement():
    cases = [assertion('摘要分点', group='草稿'), assertion('标题中文', group='草稿'),
             assertion('正式稿隐藏依据', delivery='正式稿'), assertion('单独条件')]
    compiled = compile_validation_plan(cases)
    assert len(compiled) == 3
    assert compiled[0]['assertion_names'] == ['摘要分点', '标题中文']
    assert compiled[0]['condition'] == '摘要分点\n标题中文'
    assert [a for row in compiled for a in row['assertion_names']] == [row['name'] for row in cases]


@pytest.mark.parametrize('difference', ['delivery', 'sections'])
def test_incompatible_scenarios_cannot_share_execution(difference):
    cases = [assertion('甲', group='共同执行'), assertion('乙', group='共同执行')]
    cases[1][difference] = '正式稿' if difference == 'delivery' else [
        {'heading': '摘要', 'structure': '列表'}]
    with pytest.raises(SkillReviewFormatError, match='不一致'):
        compile_validation_plan(cases)


def test_planning_has_only_approved_inputs_and_can_request_clarification():
    async def runner(prompt):
        payload = json.loads(prompt.splitlines()[-1])
        assert list(payload['reference_catalog'].values()) == [
            {'source': 'feedback', 'feedback_index': 0, 'quote': '中文'},
            {'source': 'workflow', 'quote': '规则'}, {'source': 'baseline', 'quote': '旧版'}]
        assert 'candidate' not in payload
        return json.dumps({'verdict': 'clarify', 'findings': ['条件矛盾'], 'validation_cases': []})

    with pytest.raises(SkillClarificationRequired, match='条件矛盾'):
        asyncio.run(plan_skill_validation(runner, '旧版', ['中文'], '规则'))


def test_plan_precedes_candidate_is_frozen_and_reuses_artifact_without_reusing_old_version():
    state = {}
    calls = []
    saved = []
    cases = [assertion('摘要分点', group='草稿'), assertion('标题中文', group='草稿')]

    async def call(stage, prompt):
        calls.append(stage)
        if stage == 'Skill validation plan':
            assert 'candidate' not in state
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': cases})
        if stage == 'Skill candidate':
            assert state['validation_plan']['assertions']
            return json.dumps({'original': '原规则', 'replacement': '新规则'})
        if stage == 'Skill consistency review':
            # 候选审查返回的场景不能取代已冻结计划。
            return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [assertion('偷偷删改要求')]})
        if stage == 'Weekly validation draft':
            assert state['candidate'] in prompt
            return VALID_WEEKLY_DRAFT
        if stage == 'Weekly validation review':
            return '{"verdict":"pass","findings":[]}'
        raise AssertionError(stage)

    def run():
        return asyncio.run(validate_weekly_revision(call, '原规则', ['摘要分点，标题中文。'], '完成核对。',
                           state, lambda value: saved.append(deepcopy(value)), candidate_budget=None, review_budget=None))

    assert run() == ('pass', [])
    assert calls == ['Skill validation plan', 'Skill candidate', 'Skill consistency review',
                     'Weekly validation draft', 'Weekly validation review']
    plan = deepcopy(state['validation_plan'])
    assert len(state['validation_cases']) == 1
    assert state['validation_cases'][0]['assertion_names'] == ['摘要分点', '标题中文']
    assert saved[0]['validation_plan'] == plan and 'candidate' not in saved[0]
    assert state['reviewed_candidate_digest'] == sha256('新规则'.encode()).hexdigest()
    calls.clear()
    assert run() == ('pass', [])
    assert calls == []
    state['candidate'] = '另一版规则'
    assert run() == ('pass', [])
    assert calls == ['Skill consistency review', 'Weekly validation draft', 'Weekly validation review']
    assert state['validation_plan'] == plan
    state['validation_cases'][0]['condition'] = '放宽要求'
    with pytest.raises(StateConflict, match='validation_rules_changed'):
        run()


def test_frozen_plan_does_not_remove_low_risk_consistency_boundaries():
    from personal_ai.agents.experience import review_skill_revision

    async def runner(prompt):
        assert '专业判断、关键步骤、权限或强制审查' in prompt
        assert '验收计划已在候选生成前冻结' in prompt
        assert '通过时返回非空 validation_cases' not in prompt
        return '{"verdict":"pass","findings":[]}'

    assert asyncio.run(review_skill_revision(runner, '旧版', '新版', {}, presentation_only=True,
                                              validation_plan={'assertions': []})) == []


def test_export_includes_frozen_plan_and_artifact_requirement_mapping(tmp_path):
    from personal_ai.artifacts.exports import export_skill_revision
    from test_skill_revision_export import record

    item = record()
    plan = {'inputs_sha256': '输入摘要', 'assertions': [assertion('摘要分点') | {
        'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '摘要分点'}]}]}
    item['artifacts']['validation_plan'] = plan
    item['artifacts']['reviewed_candidate_digest'] = '候选摘要'
    item['artifacts']['validation_cases'][0]['assertion_names'] = ['摘要分点', '标题中文']
    output = export_skill_revision(item, tmp_path)
    assert json.loads((output / 'validation-plan.json').read_text()) == plan
    text = (output / 'README.md').read_text()
    assert '摘要分点、标题中文' in text and '候选摘要' in text
    assert '摘要分点：用户反馈 1' in text


@pytest.mark.parametrize('change', ['candidate', 'missing_plan'])
def test_publication_rejects_evidence_from_another_candidate(weekly_revision_context, change):
    from personal_ai.persistence.database import StateConflict
    from test_weekly import freeze_validation_state

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    state = {'candidate': '# 候选', 'validation_cases': [assertion('摘要分点')],
             'samples': {'摘要分点': VALID_WEEKLY_DRAFT}, 'verified': ['摘要分点'],
             'sample_reviews': {'摘要分点': {'verdict': 'pass', 'findings': []}}}
    freeze_validation_state(state, skills.get(job['parent'])['markdown'], job['feedback'])
    if change == 'candidate':
        state['candidate'] = '# 尚未独审的新候选'
    else:
        state.pop('validation_plan')
    with pytest.raises(StateConflict, match='冻结验收计划并完成当前候选审查'):
        revisions.publish(skills, job, state, '已验收材料 1')
    with store.session() as db:
        assert revisions.read(db, job['id'])['published_version'] is None


@pytest.mark.parametrize('defect', ['missing_sources', 'foreign_quote', 'wrong_index', 'candidate_source',
                                  'missing_feedback', 'workflow_index', 'old_baseline'])
def test_planner_rejects_ungrounded_or_incomplete_sources(defect):
    from personal_ai.agents.experience import SkillReviewFormatError

    case = assertion('摘要与标题')
    case['sources'] = [
        {'source': 'feedback', 'feedback_index': 0, 'quote': '摘要分点'},
        {'source': 'feedback', 'feedback_index': 1, 'quote': '中文标题'},
    ]
    if defect == 'missing_sources':
        case.pop('sources')
    elif defect == 'foreign_quote':
        case['sources'][0]['quote'] = '模型新加的要求'
    elif defect == 'wrong_index':
        case['sources'][0]['feedback_index'] = 3
    elif defect == 'candidate_source':
        case['sources'][0]['source'] = 'candidate'
    elif defect == 'missing_feedback':
        case['sources'].pop()
    elif defect == 'workflow_index':
        case['sources'][0]['source'] = 'workflow'
    elif defect == 'old_baseline':
        case['sources'].append({'source': 'baseline', 'quote': '另一份基线'})
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]})

    with pytest.raises(SkillReviewFormatError, match='验收计划格式无效'):
        asyncio.run(plan_skill_validation(runner, '当前基线', ['摘要分点', '中文标题'], '事实核验'))
    assert len(calls) == 2
    assert '上一轮计划响应无效' in calls[1]


def test_planner_keeps_feedback_workflow_and_baseline_references_in_frozen_plan():
    case = assertion('按确认要求写作')
    case['sources'] = [
        {'source': 'feedback', 'feedback_index': 0, 'quote': '摘要分点'},
        {'source': 'workflow', 'quote': '事实核验'},
        {'source': 'baseline', 'quote': '保留项目状态'},
    ]

    async def runner(prompt):
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]})

    result = asyncio.run(plan_skill_validation(runner, '保留项目状态。', ['摘要分点。'], '必须事实核验。'))
    assert result[0]['sources'] == case['sources']
    compiled = compile_validation_plan(result)
    assert compiled[0]['assertion_names'] == [case['name']]
    assert 'sources' not in compiled[0]


def test_protocol_failure_is_not_routed_to_skill_and_recovery_clears_old_classification(weekly_revision_context):
    from personal_ai.application.skill_revision_service import run_skill_revision
    from test_weekly import coverage_or_no_change

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    calls = []

    async def invalid(prompt):
        calls.append(prompt)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [assertion('摘要分点')]})

    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=lambda _: (invalid, 'test')))
    result = revisions.status(skills, scope, queued['id'])
    assert result['status'] == 'waiting' and result['failure_kind'] == 'protocol'
    assert result['repair_rounds']['used'] == 0 and len(calls) == 2
    before = result.copy()
    diagnosis = revisions.diagnose(skills, scope, queued['id'])
    assert diagnosis['category'] == 'protocol_failure' and diagnosis['suggested_layer'] is None
    assert revisions.status(skills, scope, queued['id']) == before

    async def recovered(prompt):
        calls.append(prompt)
        return coverage_or_no_change(prompt)

    revisions.resume(skills, scope, queued['id'])
    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                   resolve_runner=lambda _: (recovered, 'test')))
    result = revisions.status(skills, scope, queued['id'])
    assert result['status'] == 'no_change' and 'failure_kind' not in result
    finished = revisions.diagnose(skills, scope, queued['id'])
    assert '无需修改' in finished['next_action'] and 'published_version' not in finished
    assert result['usage']['attempted_dispatches'] == 5
    assert result['repair_rounds']['used'] == 0


def test_exhausted_protocol_failure_diagnosis_reports_validation_budget(weekly_revision_context):
    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)

    async def invalid(prompt):
        return '{}'

    for cycle in range(2):
        if cycle:
            revisions.resume(skills, scope, queued['id'])
        asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'),
                                       resolve_runner=lambda _: (invalid, 'test')))
    diagnosis = revisions.diagnose(skills, scope, queued['id'])
    assert diagnosis['category'] == 'protocol_failure' and diagnosis['suggested_layer'] is None
    assert diagnosis['validation_budget'] == {'used': 3, 'limit': 3}
    assert '验证派发额度已用完' in diagnosis['next_action']
    assert f'resume-skill-revision {queued["id"]} --extra-calls 次数' in diagnosis['next_action']
    assert diagnosis['usage']['attempted_dispatches'] == 3


@pytest.mark.parametrize('overflow', ['validation_cases', 'sources'])
def test_plan_retry_identifies_overflow_field_and_limit_without_echoing_input(overflow):
    prompts, diagnostics = [], []
    valid = assertion('中文') | {'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '中文'}]}
    invalid = deepcopy(valid)
    invalid['name'] = '不应回显的私密名称'
    if overflow == 'sources':
        invalid['sources'] *= 9
    payload = {'verdict': 'pass', 'findings': [], 'validation_cases': [invalid] * (9 if overflow == 'validation_cases' else 1)}

    async def runner(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return json.dumps(payload, ensure_ascii=False)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [valid]}, ensure_ascii=False)

    result = asyncio.run(plan_skill_validation(runner, '基线', ['中文'], '规则', on_format_error=diagnostics.append))
    assert result[0]['name'] == '中文' and len(prompts) == 2
    detail, = diagnostics
    assert 'validation_cases' in detail and 'too_long' in detail
    assert 'max_length=8' in detail and 'actual_length=9' in detail
    if overflow == 'sources':
        assert 'validation_cases.0.sources' in detail
        assert '每项 sources 最多 8 个编号' in prompts[1]
        assert '为每个条件及例外保留直接支持的引文' in prompts[1]
    assert '不应回显的私密名称' not in detail and detail in prompts[1]


def test_weekly_plan_schema_uses_reference_ids_and_overflow_retry_preserves_requirements():
    calls = []
    cases = [assertion(f'验收项{i}', group='共同稿件') | {'sources': ['R1']} for i in range(9)]

    async def runner(prompt):
        calls.append(prompt)
        schema, _ = json.JSONDecoder().raw_decode(prompt.split('完整响应 JSON Schema：', 1)[1])
        sources = schema['$defs']['SkillPlannedRequirement']['properties']['sources']
        assert sources['items'] == {'type': 'string', 'pattern': '^R[1-9][0-9]*$'}
        assert sources['maxItems'] == 8
        combined = dict(cases[7], condition=cases[7]['condition'] + '及' + cases[8]['condition'])
        selected = cases if len(calls) == 1 else [*cases[:7], combined]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': selected})

    result = asyncio.run(plan_skill_validation(runner, '基线', ['明确反馈'], '规则'))
    assert len(result) == 8
    assert '计划共返回 9 项，上限为 8 项' in calls[1]
    assert '同一执行组内先合并可共同核验的条件，保留其引用和适用条件' in calls[1]
    scenario, = compile_validation_plan(result)
    assert all(case['condition'] in scenario['condition'] for case in cases)
    assert all(case['sources'][0]['quote'] == '明确反馈' for case in result)


def test_weekly_plan_retry_identifies_missing_feedback_reference():
    feedback = ['按项目归属记录风险', '保留测试进行中状态']
    prompts, errors = [], []

    async def runner(prompt):
        prompts.append(prompt)
        data = json.loads(prompt.splitlines()[-1])
        assert data['feedback_references'] == {'0': ['R1'], '1': ['R2']}
        references = ['R1'] if len(prompts) == 1 else ['R1', 'R2']
        case = assertion('项目事实') | {'sources': references}
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]})

    result = asyncio.run(plan_skill_validation(runner, '基线', feedback, '规则', on_format_error=errors.append))
    assert len(prompts) == 2
    detail, = errors
    assert '缺少 feedback_index：1。' in detail
    assert feedback[1] not in detail
    assert detail in prompts[1]
    assert '将事实、归属和状态要求写入 condition' in prompts[0]
    assert [ref['feedback_index'] for ref in result[0]['sources']] == [0, 1]


def test_plan_format_diagnostic_redacts_unrecognized_field_names():
    captured = []

    async def runner(prompt):
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [], '私密额外字段': '私密输入'})

    from personal_ai.agents.experience import SkillReviewFormatError
    with pytest.raises(SkillReviewFormatError) as error:
        asyncio.run(plan_skill_validation(runner, '基线', ['反馈'], '规则', on_format_error=captured.append))
    assert 'extra_forbidden' in str(error.value)
    assert '额外字段' in str(error.value)
    assert '私密' not in str(error.value)


def test_conflicting_model_delivery_is_retried_as_protocol():
    calls, errors = [], []
    cases = [assertion('甲', group='同组'), assertion('乙', delivery='正式稿', group='同组')]
    for case in cases:
        case['sources'] = ['R1']

    async def runner(prompt):
        calls.append(prompt)
        selected = cases if len(calls) == 1 else [cases[0], dict(cases[1], execution_group='另一组')]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': selected})

    result = asyncio.run(plan_skill_validation(runner, '旧基线', ['中文'], '规则', on_format_error=errors.append))
    assert [case['name'] for case in result] == ['甲', '乙'] and len(calls) == 2
    assert len(errors) == 1 and '同一执行组' in errors[0]
    assert 'validation_cases[0] 与 validation_cases[1] 的 delivery 不一致' in errors[0]
    assert '沿用默认布局时省略 group_layouts' in calls[1]
    assert errors[0] in calls[1]


def test_weekly_model_moves_case_layout_to_group_before_freezing():
    calls, errors = [], []
    sections = [{'heading': '进展', 'structure': '列表'}]
    cases = [assertion(name, group='共同稿件') | {'sources': ['R1']} for name in ('事实', '结构')]
    cases[1]['section_checks'] = sections

    async def runner(prompt):
        calls.append(prompt)
        response = {'verdict': 'pass', 'findings': [], 'validation_cases': cases}
        if len(calls) == 1:
            response['validation_cases'] = [dict(case, sections=sections) for case in cases]
        else:
            response['group_layouts'] = {'共同稿件': sections}
        return json.dumps(response)

    result = asyncio.run(plan_skill_validation(runner, '基线', ['采用进展列表'], '规则', on_format_error=errors.append))
    assert len(calls) == 2 and len(errors) == 1
    assert 'group_layouts' in errors[0] and 'section_checks' in errors[0]
    assert errors[0] in calls[1]
    plan, = compile_validation_plan(result)
    assert plan['assertion_names'] == ['事实', '结构']
    assert plan['sections'][0]['heading'] == plan['section_checks'][0]['heading'] == '进展'


@pytest.mark.parametrize('defect', [None, 'unknown_group', 'mixed_layout', 'invalid_section', 'delivery_conflict'])
def test_weekly_plan_reads_one_custom_layout_per_execution_group(defect):
    from personal_ai.agents.experience import SkillReviewFormatError

    sections = [{'heading': '进展', 'structure': '列表'}]
    cases = [assertion(name, group='共同稿件') | {'sources': ['R1']} for name in ('事实', '结构')]
    cases[1]['section_checks'] = sections
    layouts = {'共同稿件': sections}
    if defect == 'unknown_group':
        layouts = {'其他稿件': sections}
    elif defect == 'mixed_layout':
        cases[0]['sections'] = sections
    elif defect == 'invalid_section':
        layouts = {'共同稿件': [{'heading': '进展', 'structure': '未知'}]}
    elif defect == 'delivery_conflict':
        cases[1]['delivery'] = '正式稿'

    async def runner(prompt):
        assert '检查项内省略 sections' in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': cases, 'group_layouts': layouts})

    if defect:
        with pytest.raises(SkillReviewFormatError):
            asyncio.run(plan_skill_validation(runner, '基线', ['采用进展列表'], '规则'))
    else:
        result = asyncio.run(plan_skill_validation(runner, '基线', ['采用进展列表'], '规则'))
        assert result[0]['sections'] == result[1]['sections']
        assert result[1]['section_checks'] == result[1]['sections']
        plan, = compile_validation_plan(result)
        assert plan['assertion_names'] == ['事实', '结构']
        assert plan['sections'][0]['heading'] == '进展'


def test_resumed_plan_uses_group_correction_guidance_for_existing_checkpoint():
    async def runner(prompt):
        assert '上一轮计划响应无效' in prompt
        assert '改变完整布局时只在 group_layouts 按组填写一次' in prompt
        assert '保留所有检查条件、局部约束和引用' in prompt
        return json.dumps({'verdict': 'pass', 'findings': [],
                           'validation_cases': [dict(assertion('甲'), sources=['R1'])]})

    result = asyncio.run(plan_skill_validation(
        runner, '旧基线', ['中文'], '规则',
        previous_format_error='响应: 同一执行组的交付阶段或章节结构不一致，请明确验证条件。'))
    assert result[0]['sources'][0]['quote'] == '中文'


def test_resume_corrects_only_known_legacy_plan_group_misclassification(weekly_revision_context):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    diagnostic = '同一执行组的交付阶段或章节结构不一致，请明确验证条件。'
    checkpoint = job['checkpoint'] | {'stage': 'Skill validation plan', 'clarification_required': True,
                                     'failure_kind': 'input', 'repairs': 2}
    revisions.save(job, checkpoint, status='waiting', diagnostic=diagnostic)
    resumed = revisions.resume(skills, scope, job['id'])
    assert resumed['id'] == job['id'] and resumed['checkpoint']['repairs'] == 2
    assert resumed['checkpoint']['failure_kind'] == 'protocol'
    assert 'clarification_required' not in resumed['checkpoint']
    assert resumed['checkpoint']['decision_history'][-1]['diagnostic'] == diagnostic
    assert revisions.status(skills, scope, job['id'])['usage']['attempted_dispatches'] == 0


@pytest.mark.parametrize('stage', ['Skill consistency review', 'Skill validation plan'])
def test_actual_clarification_cannot_be_cleared_by_protocol_recovery(weekly_revision_context, stage):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    revisions.save(job, job['checkpoint'] | {'stage': stage, 'clarification_required': True},
                   status='waiting', diagnostic='用户反馈中两项条件无法确定')
    with pytest.raises(StateConflict, match='澄清后的长期反馈'):
        revisions.resume(skills, scope, job['id'])


def test_skill_prompt_uses_lossless_compact_json_before_evidence_excerpts():
    from personal_ai.agents.experience import _fit_skill_prompt
    from personal_ai.runtime.context import ContextBudget, REQUEST_OVERHEAD

    prefix = '审查完整输入。\n'
    payload = {'baseline': '基线', 'evidence': {'feedback': [{'input': '需完整保留的证据。' * 200,
                                                          'output': '原稿'} for _ in range(4)]}}
    compact = prefix + json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    budget = ContextBudget((len(compact.encode()) + 2) // 3 + REQUEST_OVERHEAD + 100, 100)
    assert not budget.fits(prefix + json.dumps(payload, ensure_ascii=False))
    actual = _fit_skill_prompt(prefix, payload, budget)
    assert actual == compact and json.loads(actual.splitlines()[-1]) == payload
    assert 'omitted_chars' not in actual


def test_local_checks_share_one_full_document_without_becoming_its_layout():
    cases = [assertion('摘要要求', group='正式稿'), assertion('项目状态要求', group='正式稿')]
    cases[0]['section_checks'] = [{'heading': '摘要', 'structure': '列表'}]
    cases[1]['section_checks'] = [{'heading': '项目状态', 'structure': '表格', 'columns': ['项目', '状态']}]
    compiled = compile_validation_plan(cases)
    assert len(compiled) == 1
    assert 'sections' not in compiled[0]
    assert [c['heading'] for c in compiled[0]['section_checks']] == ['摘要', '项目状态']
    assert compiled[0]['assertion_names'] == ['摘要要求', '项目状态要求']


def test_conflicting_local_checks_cannot_freeze_as_a_shared_execution():
    cases = [assertion('摘要列表', group='草稿'), assertion('摘要段落', group='草稿')]
    cases[0]['section_checks'] = [{'heading': '摘要', 'structure': '列表'}]
    cases[1]['section_checks'] = [{'heading': '摘要', 'structure': '段落'}]
    with pytest.raises(SkillReviewFormatError, match='局部章节'):
        compile_validation_plan(cases)


def test_partial_layout_is_rejected_before_candidate_generation():
    cases = [assertion('完整结构', group='完整稿'), assertion('检查摘要', group='摘要稿')]
    layouts = {'完整稿': [{'heading': heading, 'structure': '列表'}
                          for heading in ['摘要', '项目状态', '本周进展', '风险', '下一步']],
               '摘要稿': [{'heading': '摘要', 'structure': '列表'}]}
    for case in cases:
        case['sources'] = ['R1']
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': cases, 'group_layouts': layouts})

    with pytest.raises(SkillReviewFormatError, match='section_checks'):
        asyncio.run(plan_skill_validation(runner, '原规则', ['摘要分点'], '工作流'))
    assert len(calls) == 2


def test_local_section_checks_keep_full_weekly_structure_and_priority_gate():
    from personal_ai.workflows.weekly.format import format_findings
    checks = [{'heading': '摘要', 'structure': '列表', 'columns': [], 'allow_empty': False}]
    assert format_findings(VALID_WEEKLY_DRAFT, section_checks=checks) == []
    only_summary = '## 摘要\n- 完成核对。\n'
    assert format_findings(only_summary, section_checks=checks)
    assert format_findings(VALID_WEEKLY_DRAFT, section_checks=[{**checks[0], 'structure': '表格'}])


def test_weekly_validation_runs_all_local_checks_on_one_complete_sample():
    state, stages = {}, []
    cases = [assertion('摘要', group='共同草稿'), assertion('状态', group='共同草稿')]
    cases[0]['section_checks'] = [{'heading': '摘要', 'structure': '列表'}]
    cases[1]['section_checks'] = [{'heading': '项目状态', 'structure': '表格', 'columns': ['项目', '状态']}]
    async def call(stage, prompt):
        stages.append(stage)
        if stage == 'Skill validation plan':
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': cases})
        if stage == 'Skill candidate':
            return json.dumps({'original': '原规则', 'replacement': '新规则'})
        if stage == 'Skill consistency review':
            return '{"verdict":"pass","findings":[],"validation_cases":[]}'
        if stage == 'Weekly validation draft':
            assert '项目周报' in prompt
            return VALID_WEEKLY_DRAFT
        if stage == 'Weekly validation review':
            assert '摘要\n状态' in prompt or '摘要\\n状态' in prompt
            return '{"verdict":"pass","findings":[]}'
        raise AssertionError(stage)
    result = asyncio.run(validate_weekly_revision(call, '原规则', ['摘要和状态'], '完成核对。', state,
                        lambda value: None, candidate_budget=None, review_budget=None))
    assert result == ('pass', [])
    assert stages.count('Weekly validation draft') == 1
    assert stages.count('Weekly validation review') == 1
    assert state['validation_cases'][0]['assertion_names'] == ['摘要', '状态']


def test_shared_local_check_keeps_stricter_empty_and_column_requirements():
    cases = [assertion('结构', group='草稿'), assertion('具体列', group='草稿')]
    cases[0]['section_checks'] = [{'heading': '项目状态', 'structure': '表格', 'allow_empty': True}]
    cases[1]['section_checks'] = [{'heading': '项目状态', 'structure': '表格', 'columns': ['项目', '状态']}]
    check = compile_validation_plan(cases)[0]['section_checks'][0]
    assert check['allow_empty'] is False
    assert check['columns'] == ['项目', '状态']


def test_candidate_sample_cannot_borrow_the_review_rules_to_hide_missing_skill_rules():
    state = {}
    secret = '仅供审查的章节断言标记'
    async def call(stage, prompt):
        if stage == 'Skill validation plan':
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [],
                'validation_cases': [assertion(secret)]})
        if stage == 'Skill candidate':
            return json.dumps({'original': '原规则', 'replacement': '候选自己的规则'})
        if stage == 'Skill consistency review':
            return '{"verdict":"pass","findings":[],"validation_cases":[]}'
        if stage == 'Weekly validation draft':
            assert '候选自己的规则' in prompt
            assert '原始事实标记' in prompt
            assert secret not in prompt
            assert '风险使用表格，列顺序固定为' not in prompt
            assert '验证条件' not in prompt
            return VALID_WEEKLY_DRAFT
        if stage == 'Weekly validation review':
            assert secret in prompt
            assert '风险使用表格，列顺序固定为' in prompt
            return '{"verdict":"pass","findings":[]}'
        raise AssertionError(stage)
    assert asyncio.run(validate_weekly_revision(call, '原规则', ['完整反馈'], '原始事实标记', state,
                        lambda value: None, candidate_budget=None, review_budget=None)) == ('pass', [])


def test_reference_ids_expand_only_to_authorized_original_text():
    async def runner(prompt):
        catalog = json.loads(prompt.splitlines()[-1])['reference_catalog']
        assert all(len(item['quote']) <= 400 for item in catalog.values())
        selected = list(catalog)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
            assertion('核对全部要求') | {'sources': selected}]})
    result = asyncio.run(plan_skill_validation(runner, '旧规则', ['明确反馈'], '批准规则'))
    assert result[0]['sources'] == [
        {'source': 'feedback', 'feedback_index': 0, 'quote': '明确反馈'},
        {'source': 'workflow', 'quote': '批准规则'},
        {'source': 'baseline', 'quote': '旧规则'},
    ]


def test_compact_package_plan_retains_reference_and_group_validation():
    prompts = []
    plan = lambda ids: {'verdict': 'pass', 'findings': [], 'validation_cases': [
        assertion('核对原要求', group='同份草稿') | {'sources': ids}]}

    async def legacy(prompt):
        prompts.append(prompt)
        return json.dumps(plan(['R1', 'R2']))

    async def compact(prompt):
        prompts.append(prompt)
        ids = ['R1', '未知编号'] if len(prompts) == 2 else ['R1', 'R2']
        return json.dumps(plan(ids))

    args = ('旧规则', ['明确反馈'], '批准规则')
    options = {'weekly_layout': False, 'max_execution_groups': 4}
    expected = asyncio.run(plan_skill_validation(legacy, *args, **options))
    actual = asyncio.run(plan_skill_validation(compact, *args, **options, package_prompt_version=1))
    assert actual == expected
    assert len(prompts[1]) < len(prompts[0])
    assert prompts[0].splitlines()[-1] == prompts[1].splitlines()[-1]
    assert '最多支持 4 个执行组' in prompts[1]
    assert 'sources 包含未知目录编号' in prompts[2]


def test_package_plan_distinguishes_skill_headings_and_tool_evidence_from_delivery_layout():
    async def runner(prompt):
        assert 'Skill 正文中的标题只是该文档的导航' in prompt
        assert '工具、资源路径或核验过程要求写进 condition' in prompt
        assert '只有明确要求在交付物中披露时' in prompt
        catalog = json.loads(prompt.splitlines()[-1])['reference_catalog']
        assert catalog['R3']['quote'] == '# 回滚核对'
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
            assertion('从配套文件读取，首行添加回滚标识前缀') | {'sources': ['R1', 'R2', 'R4']}]})

    cases = asyncio.run(plan_skill_validation(runner, '# 回滚核对\n读取配套文件', ['首行添加回滚标识前缀'],
                                               '保留核对事实', weekly_layout=False, package_prompt_version=2))
    assert 'sections' not in cases[0]
    assert 'section_checks' not in cases[0]


@pytest.mark.parametrize('expressly_required', [False, True])
def test_package_plan_requires_evidence_beyond_skill_heading(expressly_required):
    errors = []
    format_rule = '交付物必须包含「回滚核对」章节' if expressly_required else '保留核对事实'

    async def runner(prompt):
        catalog = json.loads(prompt.splitlines()[-1])['reference_catalog']
        references = [key for key, entry in catalog.items() if entry['quote'] in {
            '仅问状态时只回复状态这一行', format_rule, '# 回滚核对', '读取配套文件'}]
        case = assertion('仅问状态时只回复状态这一行') | {'sources': references}
        if not errors:
            case['section_checks'] = [{'heading': '回滚核对', 'structure': '段落'}]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]})

    cases = asyncio.run(plan_skill_validation(runner, '# 回滚核对\n读取配套文件',
        ['仅问状态时只回复状态这一行'], format_rule, weekly_layout=False,
        package_prompt_version=3, on_format_error=errors.append))
    if expressly_required:
        assert not errors
        assert cases[0]['section_checks'][0]['heading'] == '回滚核对'
    else:
        assert len(errors) == 1 and 'Skill 源标题' in errors[0]
        assert 'section_checks' not in cases[0]


@pytest.mark.parametrize('version', [3, 4, 5, 6, 7])
def test_package_planner_prompt_versions_conditional_scope_guidance(version):
    async def runner(prompt):
        assert ('只问某项时只回复该项' in prompt) is (version >= 4)
        assert ('在同一场景内分别核对事实依据和交付格式' in prompt) is (version >= 5)
        assert ('材料与固定结论确实矛盾时才澄清' in prompt) is (version >= 5)
        assert ('顶层必须有 verdict 和 findings' in prompt) is (version >= 6)
        assert ('填写 findings: []' in prompt) is (version >= 6)
        assert ('省略未使用字段。' in prompt) is (version < 6)
        assert ('在 text_checks 中逐字填写 contains' in prompt) is (version >= 7)
        assert ('首行位置仍写入 condition' in prompt) is (version >= 7)
        case = assertion(condition) | {'sources': ['R1']}
        if version >= 7:
            case['text_checks'] = [{'mode': 'contains', 'text': '状态：'}]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]})

    condition = '只问状态时只回复一行，以「状态：」开头'
    cases = asyncio.run(plan_skill_validation(runner, '完整核对使用两行', [condition],
        '保留核对事实', weekly_layout=False, package_prompt_version=version))
    assert cases[0]['condition'] == condition
    assert cases[0].get('text_checks') == ([{'mode': 'contains', 'text': '状态：'}] if version >= 7 else None)


def test_unknown_reference_id_retries_without_exposing_the_invalid_value():
    errors, calls = [], []
    async def runner(prompt):
        calls.append(prompt)
        catalog = json.loads(prompt.splitlines()[-1])['reference_catalog']
        sources = ['私密错误编号'] if len(calls) == 1 else [next(iter(catalog))]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [assertion('反馈') | {'sources': sources}]})
    result = asyncio.run(plan_skill_validation(runner, '基线', ['反馈'], '规则', on_format_error=errors.append))
    assert result[0]['sources'][0]['quote'] == '反馈'
    assert len(calls) == 2 and '未知' in errors[0]
    assert '私密错误编号' not in errors[0]


def test_reference_catalog_preserves_long_line_content_and_separate_feedback_indices():
    feedback = ['甲' * 450 + '乙' * 450, '第二条反馈']
    async def runner(prompt):
        catalog = json.loads(prompt.splitlines()[-1])['reference_catalog']
        first = [item['quote'] for item in catalog.values() if item.get('feedback_index') == 0]
        assert ''.join(first) == feedback[0]
        assert all(len(part) <= 400 for part in first)
        selected = [key for key, item in catalog.items() if item['source'] == 'feedback']
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [assertion('两条反馈') | {'sources': selected}]})
    result = asyncio.run(plan_skill_validation(runner, '基线', feedback, '规则'))
    assert {item['feedback_index'] for item in result[0]['sources']} == {0, 1}


def test_oversized_reference_catalog_compacts_only_exact_duplicates_before_dispatch():
    from personal_ai.runtime.context import ContextBudget, ContextLimit

    budget = ContextBudget(16000, 2000)
    quote = '保留原始状态证据。'
    async def runner(prompt):
        data = json.loads(prompt.splitlines()[-1])
        catalog = data['reference_catalog']
        assert data['feedback_references'] == {'0': ['R1'], '1': ['R2']}
        assert [item['source'] for item in catalog.values()] == ['feedback', 'feedback', 'workflow', 'baseline']
        assert [item['feedback_index'] for item in list(catalog.values())[:2]] == [0, 1]
        selected = [key for key, item in catalog.items() if item['source'] == 'feedback']
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [assertion('两条反馈') | {'sources': selected}]})

    asyncio.run(plan_skill_validation(runner, (quote + '\n') * 2000, [quote, quote], quote, budget=budget))
    unique = '\n'.join('独立业务规则 ' + str(index) for index in range(4000))
    with pytest.raises(ContextLimit):
        asyncio.run(plan_skill_validation(runner, unique, [quote], quote, budget=budget))


def test_package_planner_retries_excess_groups_without_dropping_assertions():
    calls = []
    failures = []
    cases = [assertion(f'检查{i}', group=f'组{i}') | {'sources': ['R1']} for i in range(7)]

    async def runner(prompt):
        calls.append(prompt)
        assert '最多支持 4 个执行组' in prompt
        selected = cases if len(calls) == 1 else [dict(case, execution_group='共同草稿') for case in cases]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': selected})

    result = asyncio.run(plan_skill_validation(runner, '旧基线', ['中文'], '规则', weekly_layout=False,
                                               max_execution_groups=4, on_format_error=failures.append))
    assert len(calls) == 2 and len(failures) == 1
    assert '计划有 7 个' in failures[0] and failures[0] in calls[1]
    assert [case['name'] for case in result] == [case['name'] for case in cases]
    assert all(case['sources'][0]['quote'] == '中文' for case in result)
    compiled = compile_validation_plan(result)
    assert len(compiled) == 1 and len(compiled[0]['assertion_names']) == 7


def test_package_plan_capacity_cannot_be_met_by_grouping_incompatible_deliveries():
    cases = [assertion('草稿要求', group='共同') | {'sources': ['R1']},
             assertion('正式要求', group='共同', delivery='正式稿') | {'sources': ['R1']}]
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': cases})
    with pytest.raises(SkillReviewFormatError, match='不一致'):
        asyncio.run(plan_skill_validation(runner, '旧基线', ['中文'], '规则', max_execution_groups=4))
    assert len(calls) == 2


def test_legacy_plan_protocol_does_not_gain_execution_limit_or_change_group_count():
    cases = [assertion(f'旧检查{i}', group=f'旧组{i}') | {'sources': ['R1']} for i in range(7)]
    async def runner(prompt):
        assert '当前入口最多支持' not in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': cases})
    result = asyncio.run(plan_skill_validation(runner, '旧基线', ['中文'], '规则'))
    assert len(compile_validation_plan(result)) == 7


@pytest.mark.parametrize('invented', [False, True])
def test_literal_checks_must_be_grounded_in_the_plan_source(invented):
    case = {'name': '措辞', 'condition': '不使用指定免责声明', 'delivery': '正式稿',
            'text_checks': [{'mode': 'not_contains', 'text': '无来源内容' if invented else '仅供参考'}],
            'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '不写仅供参考'}]}

    async def runner(prompt):
        assert 'text_checks' in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]})

    if invented:
        with pytest.raises(SkillReviewFormatError, match='原文片段检查'):
            asyncio.run(plan_skill_validation(runner, '原规则', ['不写仅供参考'], '核对事实'))
    else:
        result = asyncio.run(plan_skill_validation(runner, '原规则', ['不写仅供参考'], '核对事实'))
        assert compile_validation_plan(result)[0]['text_checks'] == case['text_checks']


def test_grouped_literal_checks_reject_required_text_containing_forbidden_text():
    cases = [{'name': '保留', 'condition': '保留指定短语', 'delivery': '正式稿', 'execution_group': '共同交付',
              'text_checks': [{'mode': 'contains', 'text': '本报告仅供参考'}]},
             {'name': '删除', 'condition': '删除指定短语', 'delivery': '正式稿', 'execution_group': '共同交付',
              'text_checks': [{'mode': 'not_contains', 'text': '仅供参考'}]}]
    with pytest.raises(SkillReviewFormatError, match='原文片段检查冲突'):
        compile_validation_plan(cases)
    cases[1]['text_checks'][0]['text'] = '未经核验'
    assert len(compile_validation_plan(cases)[0]['text_checks']) == 2


def test_weekly_format_keeps_existing_checks_with_literal_requirements():
    from personal_ai.workflows.weekly.format import format_findings
    assert format_findings(VALID_WEEKLY_DRAFT, text_checks=[{'mode': 'contains', 'text': '不存在的原文片段'}])
    assert format_findings('普通段落', text_checks=[{'mode': 'contains', 'text': '普通段落'}])


@pytest.mark.parametrize('version, condition, quoted, retries', [
    (8, '交付恰好两行，第一行以「编号：」开头，第二行以「状态：」开头。', True, True),
    (7, '输出两行：第一行以「编号：」开头；第二行以「状态：」开头。', True, False),
    (8, '只输出一行，以「状态：」开头。', True, True),
    (8, '第一行不得以「编号：」开头。', True, False),
    (8, '第一行以「编号：」开头。', False, False),
])
def test_planner_validates_quoted_positive_line_prefixes_before_freeze(version, condition, quoted, retries):
    errors = []
    feedback = condition if quoted else '交付须简洁。'

    async def runner(prompt):
        case = assertion('交付格式') | {'condition': condition, 'sources': ['R1']}
        if errors:
            assert '缺少固定行首的 text_checks' in prompt
            prefixes = [text for text in ('编号：', '状态：') if text in condition]
            assert all(text in errors[0] for text in prefixes)
            case['text_checks'] = [{'mode': 'contains', 'text': text} for text in prefixes]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [case]}, ensure_ascii=False)

    cases = asyncio.run(plan_skill_validation(runner, '', [feedback], '', weekly_layout=False,
        package_prompt_version=version, on_format_error=errors.append))
    assert bool(errors) is retries
    assert bool(cases[0].get('text_checks')) is retries

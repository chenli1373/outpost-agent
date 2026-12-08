"""格式门禁不推断缺陷归属；归因使用既有独立审查。"""

import asyncio
import json

import pytest

from personal_ai.workflows.weekly.revision import validate_weekly_revision
from test_weekly import VALID_WEEKLY_DRAFT, freeze_validation_state, review_evidence_reply


@pytest.mark.parametrize('target', ['skill', 'sample', None])
def test_format_failure_reaches_independent_review_without_weakening_gate(target):
    state = {'candidate': '# 本周进展\n按完整工作事项组织。',
             'validation_cases': [{'name': '正式稿', 'delivery': '正式稿', 'condition': '核对标题层级'}]}
    freeze_validation_state(state, '基线', ['沿用已批准标题层级'])
    calls = []
    async def call(stage, prompt):
        calls.append(stage)
        if stage == 'Weekly validation draft':
            assert '程序格式检查' not in prompt
            return VALID_WEEKLY_DRAFT.replace('### 完成核对', '**完成核对**')
        assert stage == 'Weekly validation review'
        assert '程序格式检查' in prompt
        assert '本周进展须按工作事项使用三级标题' in prompt
        assert '按完整工作事项组织' in prompt
        payload = json.loads(prompt.splitlines()[-1])
        assert payload['程序格式检查']
        assert all('程序格式检查' not in row['text'] for row in payload['evidence_sources']['rules']['lines'])
        response = ({'verdict': 'revise', 'findings': ['标题层级不符合批准规则'], 'repair_target': target}
                    if target else {'verdict': 'pass', 'findings': []})
        return review_evidence_reply(prompt, response)
    def run():
        return asyncio.run(validate_weekly_revision(call, '基线', ['沿用已批准标题层级'], '完成核对。',
                           state, lambda value: None, candidate_budget=None, review_budget=None))
    verdict, findings = run()
    assert verdict == ('revise' if target == 'skill' else 'redraft')
    assert any('三级标题' in finding for finding in findings)
    assert not state['verified']
    assert calls == ['Weekly validation draft', 'Weekly validation review']
    assert state['sample_reviews']['正式稿']['verdict'] == ('revise' if target else 'pass')
    if target == 'skill':
        assert 'redraft_case' not in state
    else:
        assert state['redraft_case'] == '正式稿'
    calls.clear()
    assert run() == (verdict, findings)
    assert calls == []


def test_formal_sources_and_heading_failure_are_both_preserved_for_attribution():
    state = {'candidate': '候选', 'validation_cases': [
        {'name': '正式稿', 'delivery': '正式稿', 'condition': '核对正式稿'}]}
    freeze_validation_state(state, '基线', ['沿用已批准规则'])
    async def call(stage, prompt):
        if stage == 'Weekly validation draft':
            return VALID_WEEKLY_DRAFT.replace('### 完成核对', '**完成核对**\n\n依据：记录')
        assert '三级标题' in prompt and '正式稿移除面向核验的来源标注' in prompt
        return '{"verdict":"pass","findings":[]}'
    result, findings = asyncio.run(validate_weekly_revision(call, '基线', ['沿用已批准规则'], '完成核对。',
                            state, lambda value: None, candidate_budget=None, review_budget=None))
    assert result == 'redraft'
    assert len(findings) == 2

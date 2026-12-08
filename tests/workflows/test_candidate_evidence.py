"""候选归档工程验证，不代表真实Skill提炼验收。"""
import asyncio
from hashlib import sha256
import json

import pytest

from personal_ai.agents.experience import (
    SkillConsistencyConflict, SkillReviewFormatError, draft_skill,
    draft_observation_skill, draft_skill_with_repair,
)


@pytest.mark.parametrize('kind', ['text', 'revision', 'new'])
def test_candidate_evidence_survives_review_or_success(kind):
    records = []
    candidates = ['退回的候选正文', '通过的候选正文']

    async def draft(*args, **kwargs):
        text = candidates[len(records)]
        return text if kind == 'text' else (kind, text)

    async def record(value):
        records.append(value)

    async def review(text):
        if text == candidates[0]:
            raise SkillConsistencyConflict('候选与明确反馈冲突')

    asyncio.run(draft_skill_with_repair(None, '冻结基线', {}, [], draft=draft,
                                      review=review, on_attempt=record))
    # 新Skill沿用原流程，不在此循环中新增一致性审查。
    assert len(records) == (1 if kind == 'new' else 2)
    for index, entry in enumerate(records):
        assert entry['candidate_snapshot'] == {
            'markdown': candidates[index],
            'candidate_digest': sha256(candidates[index].encode()).hexdigest(),
            'baseline_digest': sha256('冻结基线'.encode()).hexdigest(),
        }


@pytest.mark.parametrize('error', [SkillReviewFormatError('格式错误'), asyncio.CancelledError()])
def test_review_interruption_keeps_generated_candidate_without_retry(error):
    records = []

    async def draft(*args, **kwargs):
        return '审查前已生成的候选'

    async def review(text):
        raise error

    async def record(value):
        records.append(value)

    with pytest.raises(type(error)):
        asyncio.run(draft_skill_with_repair(None, '基线', {}, [], draft=draft,
                                          review=review, on_attempt=record))
    assert len(records) == 1
    assert records[0]['candidate_snapshot']['markdown'] == '审查前已生成的候选'
    assert records[0]['validation'] is None


@pytest.mark.parametrize('observation', [False, True])
def test_retry_prompt_omits_archived_candidate_but_keeps_findings(observation):
    history = [{'attempt': 1, 'status': 'failed', 'error': '需保留明确规则',
                'candidate_snapshot': {'markdown': '归档正文不应进入提示'}}]
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'original': '原规则', 'replacement': '修订规则'}, ensure_ascii=False)

    if observation:
        asyncio.run(draft_observation_skill(runner, '原规则', [], 'revision', repair_history=history))
    else:
        asyncio.run(draft_skill(runner, '原规则', {}, [], repair_history=history))
    assert '需保留明确规则' in prompts[0]
    assert '归档正文不应进入提示' not in prompts[0]
    assert 'candidate_snapshot' not in prompts[0]
    assert history[0]['candidate_snapshot']['markdown'] == '归档正文不应进入提示'


def test_candidate_snapshots_persist_without_changing_active_skill(tmp_path):
    from personal_ai.application.repair_service import propose_skill_with_repair
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.registry import BASELINE, SkillVersions

    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    parent = skills.get(BASELINE)
    review_count = 0
    prompts = []

    async def runner(prompt):
        nonlocal review_count
        prompts.append(prompt)
        if '一致性审查 Agent' in prompt:
            review_count += 1
            return json.dumps({'verdict': 'revise' if review_count == 1 else 'pass',
                               'findings': ['补齐来源日期'] if review_count == 1 else []}, ensure_ascii=False)
        replacement = '先给出摘要' if review_count == 0 else '先给出来源日期，再给出直接答案'
        return json.dumps({'original': '先给出直接答案', 'replacement': replacement}, ensure_ascii=False)

    result = asyncio.run(propose_skill_with_repair(
        skills, 'scope', parent, {'feedback': [{'ticket_id': 1, 'reason': '先写来源日期'}]}, [], [],
        runner=runner, model_id='test', authorize=lambda: None, manifest={}))
    saved = Store(store.path).get_repair(result['repair_id'])
    assert saved['attempts'] == 2 and saved['status'] == 'succeeded'
    assert saved['usage']['attempted_dispatches'] == 4
    failed, succeeded = saved['history']
    assert failed['status'] == 'failed' and succeeded['status'] == 'succeeded'
    assert failed['candidate_snapshot']['markdown'] == parent['markdown'].replace('先给出直接答案', '先给出摘要')
    assert succeeded['candidate_snapshot']['markdown'] == result['markdown']
    assert failed['candidate_snapshot']['candidate_digest'] != succeeded['candidate_snapshot']['candidate_digest']
    assert 'candidate_snapshot' not in prompts[2]
    assert '补齐来源日期' in prompts[2]
    assert skills.current('scope') == BASELINE

"""失败执行证据的工程回归，不作为真实 RSI 效果证明。"""

import asyncio
import json
from hashlib import sha256

import pytest

from personal_ai.application.skill_revision_service import run_skill_revision
from personal_ai.skills.auto_revision import AutoRevisions
from test_weekly import (VALID_WEEKLY_DRAFT, coverage_or_no_change, review_evidence_reply,
                         weekly_revision_context)


@pytest.mark.parametrize('failure', ['format', 'semantic'])
@pytest.mark.parametrize('restart', [False, True])
def test_redraft_keeps_original_output_and_review_across_restart(weekly_revision_context, monkeypatch, failure, restart):
    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    bad = VALID_WEEKLY_DRAFT.replace('## 摘要', '## 摘要（Summary）') if failure == 'format' else VALID_WEEKLY_DRAFT.replace('### 完成核对', '### 完成核对\n\n旧稿特有内容')
    drafts = []
    reviews = []

    async def runner(prompt):
        if '验收规划 Agent' in prompt:
            return coverage_or_no_change(prompt)
        if '独立的经验 Agent' in prompt:
            return json.dumps({'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立审查 Agent' in prompt:
            reviews.append(prompt)
            if failure == 'semantic' and len(reviews) == 1:
                return review_evidence_reply(prompt, {'verdict': 'revise', 'repair_target': 'sample',
                                                      'findings': ['移除旧稿特有内容。']})
            return '{"verdict":"pass","findings":[]}'
        drafts.append(prompt)
        return bad if len(drafts) == 1 else VALID_WEEKLY_DRAFT

    class Crash(BaseException):
        pass

    original_save = revisions.save

    def stop_after_archive(current, state, **kwargs):
        original_save(current, state, **kwargs)
        if any(item.get('reason') == 'sample_redraft' for item in state.get('validation_history', ())):
            raise Crash

    if restart:
        monkeypatch.setattr(revisions, 'save', stop_after_archive)
        with pytest.raises(Crash):
            asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
        revisions = AutoRevisions(store)
        job = revisions.claim(scope, 'test')
        assert job is not None
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    result = revisions.status(skills, scope, job['id'], include_artifacts=True)
    assert result['status'] == 'published'
    archives = [item for item in result['artifacts']['validation_history'] if item.get('reason') == 'sample_redraft']
    assert len(archives) == 1
    evidence = archives[0]
    assert evidence['sample'] == bad
    assert len(evidence['candidate_digest']) == len(evidence['plan_digest']) == len(evidence['sample_digest']) == 64
    assert evidence['case'] == '草稿' and evidence['repairs'] == 0
    assert evidence['findings']
    if failure == 'semantic':
        assert evidence['review']['verdict'] == 'revise' and evidence['review']['evidence']
    else:
        assert evidence['review']['verdict'] == 'pass'
    assert evidence['review_requests'] == [sha256(reviews[0].encode()).hexdigest()]
    assert result['artifacts']['sample_review_requests']['草稿'] == [sha256(reviews[1].encode()).hexdigest()]
    assert result['artifacts']['samples']['草稿'] == VALID_WEEKLY_DRAFT
    assert len(drafts) == 2 and result['repair_rounds']['used'] == 1

    from pathlib import Path
    from personal_ai.artifacts.exports import export_skill_revision
    output = export_skill_revision(result, Path(scope).parent / 'exports')
    assert (output / 'previous-sample-1.md').read_text() == bad
    assert (output / 'sample-1.md').read_text() == VALID_WEEKLY_DRAFT
    report = (output / 'README.md').read_text()
    assert '原失败样稿' in report
    assert all(sha256(prompt.encode()).hexdigest() in report for prompt in reviews)
    assert (output / 'previous-sample-1-review.json').exists()


def test_new_feedback_keeps_repair_budget_and_archives_superseded_evidence(weekly_revision_context):
    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    state = {'repairs': 2, 'history': [{'error': '旧稿事实错误'}],
             'validation_history': [{'reason': 'sample_redraft', 'sample': '首次失败稿'}],
             'previous_planned_calls': 7, 'validation_limit_override': 12,
             'candidate': '旧候选', 'samples': {'正式稿': '旧正式稿'},
             'sample_reviews': {'正式稿': {'verdict': 'revise', 'findings': ['多写了计划']}},
             'validation_plan': {'requirements': ['原要求']}, 'verified': ['旧场景'],
             'completed_call': {'text': '旧响应'}}
    revisions.save(job, state, status='waiting', diagnostic='context_limit')
    updated = revisions.enqueue(skills, scope, project, 'test', '下一步只写已记录的计划。', 1)
    assert updated['id'] == queued['id']
    assert updated['generation'] == job['generation'] + 1
    checkpoint = updated['checkpoint']
    for key in ('repairs', 'history', 'validation_history', 'previous_planned_calls', 'validation_limit_override'):
        assert checkpoint[key] == state[key]
    for key in ('candidate', 'samples', 'sample_reviews', 'validation_plan', 'verified', 'completed_call'):
        assert key not in checkpoint
    archive = checkpoint['decision_history'][-1]
    assert archive['reason'] == 'feedback_updated'
    assert archive['feedback'] == ['摘要优先写结果。']
    assert archive['checkpoint']['samples'] == state['samples']
    assert archive['checkpoint']['sample_reviews'] == state['sample_reviews']
    assert 'validation_history' not in archive['checkpoint']
    restarted = AutoRevisions(store)
    with store.session() as db:
        assert restarted.read(db, queued['id'])['checkpoint'] == checkpoint
    duplicate = restarted.enqueue(skills, scope, project, 'test', '下一步只写已记录的计划。', 1)
    assert duplicate['generation'] == updated['generation']
    assert duplicate['checkpoint'] == checkpoint
    # 在途旧代次保存结果不能覆盖新反馈或复用旧通过结论。
    revisions.save(job, state | {'verified': ['旧场景', '新场景']})
    with store.session() as db:
        assert revisions.read(db, queued['id'])['checkpoint'] == checkpoint


@pytest.mark.parametrize('change', ['feedback', 'sample', 'model'])
def test_new_feedback_cannot_restart_exhausted_pending_revision(weekly_revision_context, change):
    from personal_ai.persistence.database import StateConflict
    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    state = {'repairs': 3, 'history': [{'error': '累计三轮失败'}]}
    revisions.save(job, state, status='waiting', diagnostic='context_limit')
    with pytest.raises(StateConflict, match='修复轮次已耗尽'):
        revisions.enqueue(
            skills, scope, project, 'test',
            '请再按同一要求修一次。' if change == 'feedback' else '摘要优先写结果。',
            2 if change == 'sample' else 1,
            model_plan={'configured': {}, 'roles': {'sample': {'model': 'changed'}}} if change == 'model' else None,
        )
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
    assert saved['generation'] == job['generation']
    assert saved['feedback'] == queued['feedback']
    assert saved['checkpoint'] == state


def test_historical_call_cache_stays_out_of_read_only_artifact_exports(weekly_revision_context, tmp_path):
    from personal_ai.artifacts import export_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    # 历史版本可能将已完成调用缓存连同整个检查点归档。
    archived = {'reason': 'feedback_updated', 'generation': 1, 'checkpoint': {
        'candidate': '# 原候选', 'samples': {'草稿': '# 原样稿'},
        'completed_call': {'text': '不得导出的调用缓存', 'request': {'prompt_sha256': '原请求摘要'}},
    }}
    revisions.save(job, {'decision_history': [archived]}, status='waiting')
    public = revisions.status(skills, scope, job['id'], include_artifacts=True)
    assert 'completed_call' not in public['artifacts']['decision_history'][0]['checkpoint']
    output = export_skill_revision(public, tmp_path / 'exports')
    assert '不得导出的调用缓存' not in (output / 'revision.json').read_text()
    assert (output / 'previous-generation-1-candidate.md').read_text() == '# 原候选'
    with store.session() as db:
        assert revisions.read(db, job['id'])['checkpoint']['decision_history'] == [archived]

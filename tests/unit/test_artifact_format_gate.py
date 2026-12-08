import asyncio
import json

import pytest

from personal_ai.agents.reviewer import assess_artifact


@pytest.mark.parametrize('fixed', [True, False])
def test_model_pass_with_format_error_uses_one_revision_and_keeps_original_review(fixed):
    calls, events = [], []

    async def send(stage, render):
        prompt = render('{}')
        calls.append(stage)
        if stage == 'Execution':
            return '格式错误稿'
        if stage == 'Revision':
            assert '程序格式检查' in prompt
            assert '需要三级标题' in prompt
            assert '"verdict": "pass"' in prompt
            return '正确稿' if fixed else '格式错误稿'
        return '{"verdict":"pass","findings":[]}'

    draft, review = asyncio.run(assess_artifact(
        send, '固定规则', save=lambda detail, **fields: events.append((detail, fields)),
        artifact_checks=lambda text: ['需要三级标题'] if text == '格式错误稿' else []))
    assert draft == ('正确稿' if fixed else '格式错误稿')
    assert review.verdict == 'pass' and not review.findings
    assert calls == ['Execution', 'Review', 'Revision', 'Re-review']
    assert all(json.loads(fields['review'])['verdict'] == 'pass' for _, fields in events if 'review' in fields)
    assert any('需要三级标题' in detail for detail, _ in events)


def test_format_error_does_not_override_missing_evidence_or_add_revisions():
    calls = []

    async def send(stage, render):
        calls.append(stage)
        return '草稿' if stage == 'Execution' else '{"verdict":"missing_evidence","findings":["材料不足"]}'

    _, review = asyncio.run(assess_artifact(send, '', artifact_checks=lambda _: ['需要三级标题']))
    assert review.verdict == 'missing_evidence'
    assert calls == ['Execution', 'Review']


@pytest.mark.parametrize('checkpoint,expected', [
    (('Revision', '旧稿', '{"verdict":"pass","findings":[]}'), ['Revision', 'Re-review']),
    (('Re-review', '旧稿'), ['Re-review']),
])
def test_format_gate_resumes_without_replaying_execution_or_initial_review(checkpoint, expected):
    calls = []

    async def send(stage, render):
        calls.append(stage)
        assert '旧稿' in render('{}')
        return '旧稿' if stage == 'Revision' else '{"verdict":"pass","findings":[]}'

    asyncio.run(assess_artifact(send, '', checkpoint=checkpoint, save=lambda *_a, **_k: None,
                               artifact_checks=lambda _: ['需要三级标题']))
    assert calls == expected

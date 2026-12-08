import asyncio
import json

import pytest

from personal_ai.agents.reviewer import ReviewFormatError, assess_artifact


@pytest.mark.parametrize('verdict,findings', [
    ('pass', ['仍有无依据事实。']),
    ('revise', []),
    ('revise', ['   ']),
    ('revise', ['有问题。', '']),
    ('missing_evidence', []),
    ('missing_evidence', ['\t']),
])
@pytest.mark.parametrize('stage', ['Review', 'Re-review'])
def test_contradictory_review_cannot_finish_task(verdict, findings, stage):
    calls, saved = [], []

    async def send(current_stage, render):
        calls.append(current_stage)
        if current_stage == 'Execution':
            return '草稿'
        if current_stage == 'Revision':
            return '修订稿'
        if current_stage == 'Review' and stage == 'Re-review':
            return json.dumps({'verdict': 'revise', 'findings': ['修正事实。']})
        return json.dumps({'verdict': verdict, 'findings': findings})

    with pytest.raises(ReviewFormatError):
        asyncio.run(assess_artifact(send, '仅依据原文写作。',
                                   save=lambda detail, **fields: saved.append(fields)))
    assert calls[-1] == stage
    assert not any(item.get('review_stage') == stage for item in saved)

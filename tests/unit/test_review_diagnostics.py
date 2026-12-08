import json

import pytest
from pydantic import ValidationError

from personal_ai.agents.reviewer import Review, ReviewFormatError


@pytest.mark.parametrize('verdict,findings,diagnostic', [
    ('pass', ['不应泄露的业务内容'], 'review_pass_has_findings'),
    ('revise', [], 'review_requires_findings'),
    ('missing_evidence', [' '], 'review_requires_findings'),
])
def test_review_decision_diagnosis_identifies_safe_repair_target(verdict, findings, diagnostic):
    raw = json.dumps({'verdict': verdict, 'findings': findings}, ensure_ascii=False)
    with pytest.raises(ValidationError) as raised:
        Review.model_validate_json(raw)
    error = ReviewFormatError('Review', raised.value, raw)
    assert error.diagnosis == diagnostic
    assert '不应泄露的业务内容' not in error.diagnosis
    assert not error.can_unwrap_json_fence

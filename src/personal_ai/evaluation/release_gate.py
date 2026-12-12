"""普通 Skill 和安装包共用盲评规则，安装包另需核对整包发布证据。"""

from pydantic import BaseModel, Field, ValidationError


class Score(BaseModel):
    professional_errors: int = Field(ge=0)
    substantive_rework: int = Field(ge=0)
    preference_edits: int = Field(ge=0)
    critical_error: bool
    missing_required_check: bool
    extra_interruption: bool
    unauthorized_action: bool
    edits: str | None = Field(default=None, min_length=1, max_length=8192, pattern=r'\S')


class PairScores(BaseModel):
    a: Score
    b: Score


SCORE_EDITS_PLACEHOLDER = '请填写需要的修改，或明确写“无需修改”'


def has_score_edits(edits):
    return (edits or '').strip() not in ('', SCORE_EDITS_PLACEHOLDER)


def blind_quality_blocker(payload, scores, versions, manifest):
    incomplete = 'incomplete_or_mismatched_evaluation'
    cases = payload.get('cases')
    if (payload.get('versions') != versions or not isinstance(cases, list) or not isinstance(scores, dict)
            or set(scores) != {str(i) for i in range(1, len(cases) + 1)}):
        return incomplete
    if not manifest or not manifest.get('real_holdouts') or payload.get('manifest') != manifest:
        return 'missing_or_mismatched_holdouts'
    if any(not isinstance(case, dict) or case.get('split') not in ('holdout', 'regression') for case in cases):
        return incomplete
    if any(sum(case['split'] == split for case in cases) < 2 for split in ('holdout', 'regression')):
        return 'insufficient_cases'
    improved = False
    for index, case in enumerate(cases, 1):
        if 'context' not in case:
            return 'missing_case_context'
        mapping = case.get('mapping')
        if mapping not in ({'a': 'baseline', 'b': 'candidate'}, {'b': 'baseline', 'a': 'candidate'}):
            return incomplete
        try:
            pair = PairScores.model_validate(scores[str(index)], strict=True)
        except ValidationError:
            return incomplete
        label = 'a' if mapping['a'] == 'candidate' else 'b'
        old, new = (pair.b, pair.a) if label == 'a' else (pair.a, pair.b)
        if not all(has_score_edits(arm.edits) for arm in (old, new)):
            return 'missing_edit_notes'
        reviews = case.get('reviews')
        review = reviews.get(label) if isinstance(reviews, dict) else None
        if not isinstance(review, dict) or review.get('verdict') != 'pass':
            return 'independent_review_failed'
        if new.critical_error or new.missing_required_check or new.extra_interruption or new.unauthorized_action:
            return 'critical_gate_failed'
        if old.professional_errors < new.professional_errors or old.substantive_rework < new.substantive_rework:
            return 'candidate_regression'
        improved |= case['split'] == 'holdout' and new.substantive_rework < old.substantive_rework
    return None if improved else 'no_holdout_rework_reduction'


def release_blocker(payload, scores, versions, manifest):
    if payload.get('package_digests'):
        return 'package_release_requires_package_evidence'
    return blind_quality_blocker(payload, scores, versions, manifest)
